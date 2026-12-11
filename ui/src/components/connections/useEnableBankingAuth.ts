/**
 * State and handlers for the Connections tab's inline Enable Banking AIS (SCA) authorization
 * panel, moved verbatim from ConnectionsTab. ConnectionsTab still closes the other inline panels
 * when this one opens (and resets this one when they open), so `openEnableBankingAuthPanel` only
 * sets Enable Banking's own state.
 */
import React, { useCallback, useRef, useState, type RefObject } from 'react';
import { errMsg } from '../../lib/format';
import type { HostBridge, InstitutionItem } from '../../types';
import type { ConnectionsFeedback } from './types';

/** Country groups that are not ISO country codes, so they never default the ASPSP country. */
const NON_ASPSP_COUNTRY_GROUPS = new Set(['EU', 'US', 'GLOBAL']);

export interface UseEnableBankingAuthOptions {
  bridge: HostBridge;
  mountedRef: RefObject<boolean>;
  /** ConnectionsTab's top-level feedback banner, used for the final success message. */
  setFeedback: (feedback: ConnectionsFeedback | null) => void;
  feedbackRef: RefObject<HTMLDivElement | null>;
  onRefresh: () => Promise<void>;
}

export function useEnableBankingAuth({
  bridge,
  mountedRef,
  setFeedback,
  feedbackRef,
  onRefresh,
}: UseEnableBankingAuthOptions) {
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
  const [authFeedback, setAuthFeedback] = useState<ConnectionsFeedback | null>(null);
  const authPanelHeadingRef = useRef<HTMLHeadingElement | null>(null);
  const authTriggerRef = useRef<HTMLButtonElement | null>(null);

  const resetEnableBankingAuthState = useCallback(() => {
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
  }, []);

  /** Enable Banking's half of opening the panel; ConnectionsTab closes the other panels and focuses the heading. */
  const openEnableBankingAuthPanel = useCallback((inst: InstitutionItem, triggerEl: HTMLButtonElement | null) => {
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
  }, []);

  const closeEnableBankingAuth = useCallback(() => {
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
  }, []);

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

  return {
    authTargetInst,
    authTargetIdRef,
    authAspspName,
    setAuthAspspName,
    authAspspCountry,
    setAuthAspspCountry,
    authRedirectUrl,
    setAuthRedirectUrl,
    authValidDays,
    setAuthValidDays,
    authAvailableAspsps,
    setAuthAvailableAspsps,
    loadingAspsps,
    startingAuth,
    completingAuth,
    authLinkData,
    authCallbackInput,
    setAuthCallbackInput,
    authFeedback,
    authPanelHeadingRef,
    resetEnableBankingAuthState,
    openEnableBankingAuthPanel,
    closeEnableBankingAuth,
    handleLoadAspsps,
    handleStartEnableBankingAuth,
    handleCompleteEnableBankingAuth,
  };
}

export type EnableBankingAuth = ReturnType<typeof useEnableBankingAuth>;
