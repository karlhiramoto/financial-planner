import { useCallback, useRef, useState } from 'react';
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
 * Updates model context (when supported) and dispatches a chat message with error handling
 * and unmount protection.
 */
export function useChatHandoff(bridge: HostBridge): ChatHandoffResult {
  const mountedRef = useMountedRef();
  const busyRef = useRef(false);
  const [busyChat, setBusyChat] = useState(false);
  const [chatError, setChatError] = useState<string | null>(null);

  const clearChatError = useCallback(() => setChatError(null), []);

  const handoffToChat = useCallback(
    async (prompt: string, contextPayload?: string): Promise<boolean> => {
      if (busyRef.current) return false;
      busyRef.current = true;
      setBusyChat(true);
      setChatError(null);
      try {
        if (contextPayload && bridge.canUpdateContext) {
          await bridge.updateModelContext(contextPayload);
        }
        if (!mountedRef.current) return false;
        if (bridge.canMessage) {
          await bridge.sendMessage(prompt);
        }
        return true;
      } catch (err) {
        if (mountedRef.current) {
          const msg = err instanceof Error && err.message.trim() ? err.message : 'Failed to send message to chat.';
          setChatError(msg);
        }
        return false;
      } finally {
        busyRef.current = false;
        if (mountedRef.current) {
          setBusyChat(false);
        }
      }
    },
    [bridge, mountedRef],
  );

  return { busyChat, chatError, clearChatError, handoffToChat };
}
