import React from 'react';
import { describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { isSafeHttpUrl } from '../lib/url';
import { parseValidatedNumber } from '../lib/numbers';
import { copyTextToClipboard } from '../lib/clipboard';
import { FeedbackBanner } from '../components/common/FeedbackBanner';
import { useChatHandoff } from '../hooks/useChatHandoff';
import type { HostBridge } from '../types';

function makeBridge(overrides: Partial<HostBridge> = {}): HostBridge {
  return {
    canMessage: true,
    canUpdateContext: true,
    canOpenLinks: true,
    callServerTool: vi.fn().mockResolvedValue({}),
    sendMessage: vi.fn().mockResolvedValue(undefined),
    updateModelContext: vi.fn().mockResolvedValue(undefined),
    openLink: vi.fn().mockResolvedValue(undefined),
    ...overrides,
  };
}

const ChatHandoffHarness: React.FC<{ bridge: HostBridge }> = ({ bridge }) => {
  const { busyChat, chatError, clearChatError, handoffToChat } = useChatHandoff(bridge);
  return (
    <div>
      <button
        type="button"
        disabled={busyChat}
        onClick={() => void handoffToChat('Hello advisor', 'Context JSON')}
      >
        {busyChat ? 'Sending...' : 'Send'}
      </button>
      <FeedbackBanner
        message={chatError}
        variant="danger"
        dismissLabel="Dismiss error"
        onDismiss={clearChatError}
      />
    </div>
  );
};

describe('Shared UI utilities & primitives (PR 3)', () => {
  it('validates safe HTTP/HTTPS URLs strictly', () => {
    expect(isSafeHttpUrl('https://example.com/path?a=1')).toBe(true);
    expect(isSafeHttpUrl('http://localhost:8765/')).toBe(true);
    expect(isSafeHttpUrl('javascript:alert(1)')).toBe(false);
    expect(isSafeHttpUrl('https://user:pass@example.com/')).toBe(false);
    expect(isSafeHttpUrl('https://example.com/\nfoo')).toBe(false);
    expect(isSafeHttpUrl('')).toBe(false);
  });

  it('validates finite numbers with bounds', () => {
    expect(parseValidatedNumber('42.5', 'Amount')).toEqual({ value: 42.5 });
    expect(parseValidatedNumber('', 'Amount')).toEqual({ value: null });
    expect(parseValidatedNumber('', 'Amount', { required: true }).error).toContain('required');
    expect(parseValidatedNumber('NaN', 'Amount').error).toContain('valid finite number');
    expect(parseValidatedNumber('-5', 'Amount', { min: 0, max: 100 }).error).toContain('between 0 and 100');
  });

  it('copies text safely when clipboard is available, unavailable, or rejects', async () => {
    expect(await copyTextToClipboard('')).toBe(false);
    const origDesc = Object.getOwnPropertyDescriptor(navigator, 'clipboard');
    try {
      const writeText = vi.fn().mockResolvedValue(undefined);
      Object.defineProperty(navigator, 'clipboard', { value: { writeText }, configurable: true });
      expect(await copyTextToClipboard('abc')).toBe(true);
      expect(writeText).toHaveBeenCalledWith('abc');

      Object.defineProperty(navigator, 'clipboard', { value: undefined, configurable: true });
      expect(await copyTextToClipboard('abc')).toBe(false);

      const failingWrite = vi.fn().mockRejectedValue(new Error('Permission denied'));
      Object.defineProperty(navigator, 'clipboard', { value: { writeText: failingWrite }, configurable: true });
      expect(await copyTextToClipboard('abc')).toBe(false);
    } finally {
      if (origDesc) {
        Object.defineProperty(navigator, 'clipboard', origDesc);
      } else {
        delete (navigator as unknown as Record<string, unknown>).clipboard;
      }
    }
  });

  it('FeedbackBanner renders accessible roles, CSS variants, null empty state, and dismisses cleanly', () => {
    const onDismiss = vi.fn();
    const { rerender, container } = render(
      <FeedbackBanner
        message="Something failed"
        variant="danger"
        dismissLabel="Dismiss test error"
        onDismiss={onDismiss}
      />,
    );
    const alertEl = screen.getByRole('alert');
    expect(alertEl).toHaveTextContent('Something failed');
    expect(alertEl.className).toContain('fp-alert--danger');
    fireEvent.click(screen.getByRole('button', { name: 'Dismiss test error' }));
    expect(onDismiss).toHaveBeenCalledTimes(1);

    rerender(<FeedbackBanner message="Watch out" variant="warning" />);
    const warnEl = screen.getByRole('status');
    expect(warnEl).toHaveTextContent('Watch out');
    expect(warnEl.className).toContain('fp-alert--warn');

    rerender(<FeedbackBanner message="FYI" variant="info" />);
    expect(screen.getByRole('status')).toHaveTextContent('FYI');

    rerender(<FeedbackBanner message={null} />);
    expect(container.innerHTML).toBe('');
  });

  it('useChatHandoff blocks synchronous double-sends, aborts after unmount, and handles empty errors', async () => {
    let resolveContext!: () => void;
    let resolveSend!: () => void;
    const updateModelContext = vi.fn().mockImplementation(
      () =>
        new Promise<void>((res) => {
          resolveContext = res;
        }),
    );
    const sendMessage = vi.fn().mockImplementation(
      () =>
        new Promise<void>((res) => {
          resolveSend = res;
        }),
    );
    const bridge = makeBridge({ updateModelContext, sendMessage });
    const { unmount } = render(<ChatHandoffHarness bridge={bridge} />);

    // Two synchronous clicks before React re-renders must only trigger one handoff
    const btn = screen.getByRole('button', { name: 'Send' });
    fireEvent.click(btn);
    fireEvent.click(btn);
    await waitFor(() => expect(screen.getByRole('button', { name: 'Sending...' })).toBeDisabled());
    expect(updateModelContext).toHaveBeenCalledTimes(1);

    resolveContext();
    await waitFor(() => expect(sendMessage).toHaveBeenCalledTimes(1));
    resolveSend();
    await waitFor(() => expect(screen.getByRole('button', { name: 'Send' })).not.toBeDisabled());
    unmount();

    // Unmounting mid-flight during updateModelContext must NOT dispatch sendMessage
    let resolveUnmountedCtx!: () => void;
    const unmountCtx = vi.fn().mockImplementation(
      () =>
        new Promise<void>((res) => {
          resolveUnmountedCtx = res;
        }),
    );
    const unmountSend = vi.fn().mockResolvedValue(undefined);
    const unmountView = render(<ChatHandoffHarness bridge={makeBridge({ updateModelContext: unmountCtx, sendMessage: unmountSend })} />);
    fireEvent.click(screen.getByRole('button', { name: 'Send' }));
    unmountView.unmount();
    resolveUnmountedCtx();
    await Promise.resolve();
    expect(unmountSend).not.toHaveBeenCalled();

    // Empty-message Error still surfaces a non-empty fallback alert banner
    const emptyErrBridge = makeBridge({
      sendMessage: vi.fn().mockRejectedValue(new Error('')),
    });
    const errView = render(<ChatHandoffHarness bridge={emptyErrBridge} />);
    fireEvent.click(screen.getByRole('button', { name: 'Send' }));
    await waitFor(() => expect(screen.getByRole('alert')).toHaveTextContent('Failed to send message to chat.'));
    fireEvent.click(screen.getByRole('button', { name: 'Dismiss error' }));
    expect(screen.queryByRole('alert')).toBeNull();
    errView.unmount();
  });
});
