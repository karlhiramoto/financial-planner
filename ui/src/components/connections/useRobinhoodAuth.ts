/**
 * State and handlers for the Connections tab's inline Robinhood Official MCP OAuth 2.1 PKCE + DCR
 * panel, moved verbatim from ConnectionsTab. ConnectionsTab still closes the other inline panels
 * when this one opens (and resets this one when they open), so `openRobinhoodAuthPanel` only
 * sets Robinhood's own state.
 */
import React, { useCallback, useRef, useState, type RefObject } from 'react';
import { errMsg } from '../../lib/format';
import type { HostBridge, InstitutionItem } from '../../types';
import type { ConnectionsFeedback } from './types';

export interface UseRobinhoodAuthOptions {
  bridge: HostBridge;
  mountedRef: RefObject<boolean>;
  /** ConnectionsTab's top-level feedback banner, used for the final success message. */
  setFeedback: (feedback: ConnectionsFeedback | null) => void;
  feedbackRef: RefObject<HTMLDivElement | null>;
  onRefresh: () => Promise<void>;
}

export function useRobinhoodAuth({ bridge, mountedRef, setFeedback, feedbackRef, onRefresh }: UseRobinhoodAuthOptions) {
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
  const [rhAuthFeedback, setRhAuthFeedback] = useState<ConnectionsFeedback | null>(null);
  const rhAuthPanelHeadingRef = useRef<HTMLHeadingElement | null>(null);
  const rhAuthTriggerRef = useRef<HTMLButtonElement | null>(null);

  const resetRobinhoodAuthState = useCallback(() => {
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
  }, []);

  /** Robinhood's half of opening the panel; ConnectionsTab closes the other panels and focuses the heading. */
  const openRobinhoodAuthPanel = useCallback((inst: InstitutionItem, triggerEl: HTMLButtonElement | null) => {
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
  }, []);

  const closeRobinhoodAuth = useCallback(() => {
    const triggerToRestore = rhAuthTriggerRef.current;
    resetRobinhoodAuthState();
    queueMicrotask(() => {
      triggerToRestore?.focus();
    });
  }, [resetRobinhoodAuthState]);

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

  return {
    rhAuthTargetInst,
    rhAuthTargetIdRef,
    rhRedirectUrl,
    setRhRedirectUrl,
    rhStartingAuth,
    rhCompletingAuth,
    rhAuthLinkData,
    rhCallbackInput,
    setRhCallbackInput,
    rhAuthFeedback,
    rhAuthPanelHeadingRef,
    resetRobinhoodAuthState,
    openRobinhoodAuthPanel,
    closeRobinhoodAuth,
    handleStartRobinhoodAuth,
    handleCompleteRobinhoodAuth,
    handleOpenRobinhoodLogin,
  };
}

export type RobinhoodAuth = ReturnType<typeof useRobinhoodAuth>;
