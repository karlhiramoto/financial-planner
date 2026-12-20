import { useCallback, useEffect, useRef, useState } from 'react';
import { errMsg } from '../lib/format';
import type { HostBridge } from '../types';
import { useMountedRef } from './useAsyncLifecycle';

export interface ChatHandoffResult {
  busyChat: boolean;
  chatError: string | null;
  clearChatError: () => void;
  handoffToChat: (prompt: string, contextPayload?: string) => Promise<boolean>;
}

/**
 * Shared re-entrancy-safe host chat handoff hook.
 * Reads live `bridge` capabilities through a ref, guards against unmount and optional `resetKey`
 * transitions (e.g., `live` <-> `demo` mode switches), and surfaces non-empty error messages.
 */
export function useChatHandoff(bridge: HostBridge, resetKey?: unknown): ChatHandoffResult {
  const mountedRef = useMountedRef();
  const bridgeRef = useRef(bridge);
  bridgeRef.current = bridge;

  const busyRef = useRef(false);
  const epochRef = useRef(0);
  const prevResetKeyRef = useRef(resetKey);
  const [busyChat, setBusyChat] = useState(false);
  const [chatError, setChatError] = useState<string | null>(null);

  useEffect(() => {
    if (Object.is(prevResetKeyRef.current, resetKey)) return;
    prevResetKeyRef.current = resetKey;
    epochRef.current += 1;
    busyRef.current = false;
    setBusyChat(false);
    setChatError(null);
  }, [resetKey]);

  const clearChatError = useCallback(() => setChatError(null), []);

  const handoffToChat = useCallback(
    async (prompt: string, contextPayload?: string): Promise<boolean> => {
      if (busyRef.current || !bridgeRef.current.canMessage) return false;
      const callEpoch = epochRef.current;
      busyRef.current = true;
      setBusyChat(true);
      setChatError(null);
      try {
        if (contextPayload && bridgeRef.current.canUpdateContext) {
          await bridgeRef.current.updateModelContext(contextPayload);
        }
        if (!mountedRef.current || epochRef.current !== callEpoch || !bridgeRef.current.canMessage) {
          return false;
        }
        await bridgeRef.current.sendMessage(prompt);
        return true;
      } catch (err) {
        if (mountedRef.current && epochRef.current === callEpoch) {
          const raw = err != null ? errMsg(err).trim() : '';
          setChatError(raw || 'Failed to send message to chat.');
        }
        return false;
      } finally {
        if (epochRef.current === callEpoch) {
          busyRef.current = false;
          if (mountedRef.current) {
            setBusyChat(false);
          }
        }
      }
    },
    [mountedRef],
  );

  return { busyChat, chatError, clearChatError, handoffToChat };
}
