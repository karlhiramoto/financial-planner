/**
 * State and handlers for the Connections tab's inline Plaid Hosted Link panel (new links and
 * Update Mode repairs), moved verbatim from ConnectionsTab. ConnectionsTab still closes the other
 * inline panels when this one opens (and resets this one when they open), so
 * `openPlaidLinkPanel` only sets Plaid's own state.
 */
import React, { useCallback, useEffect, useMemo, useRef, useState, type RefObject } from 'react';
import { errMsg } from '../../lib/format';
import type { ConnectionsPayload, HostBridge, InstitutionItem } from '../../types';
import type { ConnectionsFeedback } from './types';

export interface UsePlaidLinkOptions {
  bridge: HostBridge;
  /** The live payload: the panel follows its institution and closes if it disappears. */
  connections: ConnectionsPayload | null;
  mountedRef: RefObject<boolean>;
  /** ConnectionsTab's top-level feedback banner, used for the final success message. */
  setFeedback: (feedback: ConnectionsFeedback | null) => void;
  feedbackRef: RefObject<HTMLDivElement | null>;
  onRefresh: () => Promise<void>;
}

export function usePlaidLink({ bridge, connections, mountedRef, setFeedback, feedbackRef, onRefresh }: UsePlaidLinkOptions) {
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
  const [plaidFeedback, setPlaidFeedback] = useState<ConnectionsFeedback | null>(null);
  const plaidPanelHeadingRef = useRef<HTMLHeadingElement | null>(null);
  const plaidTriggerRef = useRef<HTMLButtonElement | null>(null);

  const resetPlaidLinkState = useCallback(() => {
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
  }, []);

  const activePlaidTargetInst = useMemo(() => {
    if (!plaidTargetInst || !connections) return null;
    return connections.institutions.find((i) => i.id === plaidTargetInst.id) ?? null;
  }, [connections, plaidTargetInst]);

  useEffect(() => {
    if (!plaidTargetInst || !connections) return;
    const live = connections.institutions.find((i) => i.id === plaidTargetInst.id);
    if (!live) {
      resetPlaidLinkState();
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
  }, [connections, plaidTargetInst, plaidUpdateMode, plaidLinkData?.update_mode, resetPlaidLinkState]);

  /** Plaid's half of opening the panel; ConnectionsTab closes the other panels and focuses the heading. */
  const openPlaidLinkPanel = useCallback((inst: InstitutionItem, triggerEl: HTMLButtonElement | null) => {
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
  }, []);

  const closePlaidLink = useCallback(() => {
    const triggerToRestore = plaidTriggerRef.current;
    resetPlaidLinkState();
    queueMicrotask(() => {
      triggerToRestore?.focus();
    });
  }, [resetPlaidLinkState]);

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

  /** The Step 1 Environment select; leaving the linked environment turns off Update Mode. */
  const changePlaidEnv = (value: string, plaidInstLinkedEnv: 'production' | 'sandbox') => {
    if (plaidStartingRef.current || plaidCompletingRef.current) return;
    const nextEnv = value === 'sandbox' ? 'sandbox' : 'production';
    plaidStartSeqRef.current += 1;
    plaidOpenLinkSeqRef.current += 1;
    setPlaidEnv(nextEnv);
    if (plaidUpdateMode && nextEnv !== plaidInstLinkedEnv) {
      setPlaidUpdateMode(false);
    }
    setPlaidLinkData(null);
    setPlaidFeedback(null);
  };

  /** The Repair Login (Update Mode) checkbox; turning it on restores the linked environment. */
  const changePlaidUpdateMode = (nextUpdate: boolean, plaidInstLinkedEnv: 'production' | 'sandbox') => {
    if (plaidStartingRef.current || plaidCompletingRef.current) return;
    plaidStartSeqRef.current += 1;
    plaidOpenLinkSeqRef.current += 1;
    setPlaidUpdateMode(nextUpdate);
    if (nextUpdate) {
      setPlaidEnv(plaidInstLinkedEnv);
      setPlaidManualToken('');
    }
    setPlaidLinkData(null);
    setPlaidFeedback(null);
  };

  return {
    activePlaidTargetInst,
    plaidTargetIdRef,
    plaidEnv,
    plaidUpdateMode,
    plaidStarting,
    plaidCompleting,
    plaidLinkData,
    plaidManualToken,
    setPlaidManualToken,
    plaidFeedback,
    plaidPanelHeadingRef,
    resetPlaidLinkState,
    openPlaidLinkPanel,
    closePlaidLink,
    changePlaidEnv,
    changePlaidUpdateMode,
    handleStartPlaidLink,
    handleCompletePlaidLink,
    handleOpenPlaidHostedLink,
  };
}

export type PlaidLink = ReturnType<typeof usePlaidLink>;
