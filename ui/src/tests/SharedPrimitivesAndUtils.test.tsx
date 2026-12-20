import React from 'react';
import { describe, expect, it, vi } from 'vitest';
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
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

const ChatHandoffHarness: React.FC<{ bridge: HostBridge; resetKey?: string }> = ({ bridge, resetKey }) => {
  const { busyChat, chatError, clearChatError, handoffToChat } = useChatHandoff(bridge, resetKey);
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

describe('Shared UI utilities & primitives', () => {
  it('validates safe HTTP/HTTPS URLs strictly', () => {
    expect(isSafeHttpUrl('https://example.com/path?a=1')).toBe(true);
    expect(isSafeHttpUrl('http://localhost:8765/')).toBe(true);
    expect(isSafeHttpUrl('javascript:alert(1)')).toBe(false);
    expect(isSafeHttpUrl('https://user:pass@example.com/')).toBe(false);
    expect(isSafeHttpUrl('https://example.com/\nfoo')).toBe(false);
    expect(isSafeHttpUrl(`https://example.com/${'a'.repeat(2040)}`)).toBe(false);
    expect(isSafeHttpUrl('')).toBe(false);
  });

  it('validates finite numbers with lower and upper bounds', () => {
    expect(parseValidatedNumber('42.5', 'Amount')).toEqual({ value: 42.5 });
    expect(parseValidatedNumber('', 'Amount')).toEqual({ value: null });
    expect(parseValidatedNumber('', 'Amount', { required: true }).error).toContain('required');
    expect(parseValidatedNumber('NaN', 'Amount').error).toContain('valid finite number');
    expect(parseValidatedNumber('Infinity', 'Amount').error).toContain('valid finite number');
    expect(parseValidatedNumber('-5', 'Amount', { min: 0, max: 100 }).error).toContain('between 0 and 100');
    expect(parseValidatedNumber('101', 'Amount', { min: 0, max: 100 }).error).toContain('between 0 and 100');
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

  it('FeedbackBanner renders accessible roles, CSS variants, row layout, null state, and dismisses cleanly', () => {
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
    expect(alertEl.className).toContain('fp-alert--row');
    fireEvent.click(screen.getByRole('button', { name: 'Dismiss test error' }));
    expect(onDismiss).toHaveBeenCalledTimes(1);

    rerender(<FeedbackBanner message="Watch out" variant="warning" />);
    const warnEl = screen.getByRole('status');
    expect(warnEl).toHaveTextContent('Watch out');
    expect(warnEl.className).toContain('fp-alert--warn');
    expect(warnEl.className).not.toContain('fp-alert--row');

    rerender(<FeedbackBanner message="FYI" variant="info" />);
    expect(screen.getByRole('status')).toHaveTextContent('FYI');

    rerender(<FeedbackBanner message={null} />);
    expect(container.innerHTML).toBe('');
  });

  it('useChatHandoff blocks double-sends, guards canMessage/stale bridge/unmount/resetKey, and formats errors', async () => {
    // 1. canMessage=false must NOT invoke updateModelContext or sendMessage
    const noMsgCtx = vi.fn().mockResolvedValue(undefined);
    const noMsgSend = vi.fn().mockResolvedValue(undefined);
    const noMsgView = render(
      <ChatHandoffHarness
        bridge={makeBridge({ canMessage: false, canUpdateContext: true, updateModelContext: noMsgCtx, sendMessage: noMsgSend })}
      />,
    );
    fireEvent.click(screen.getByRole('button', { name: 'Send' }));
    await Promise.resolve();
    expect(noMsgCtx).not.toHaveBeenCalled();
    expect(noMsgSend).not.toHaveBeenCalled();
    noMsgView.unmount();

    // 2. Synchronous double-click lock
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

    const btn = screen.getByRole('button', { name: 'Send' });
    act(() => {
      fireEvent.click(btn);
      fireEvent.click(btn);
    });
    await waitFor(() => expect(screen.getByRole('button', { name: 'Sending...' })).toBeDisabled());
    expect(updateModelContext).toHaveBeenCalledTimes(1);

    resolveContext();
    await waitFor(() => expect(sendMessage).toHaveBeenCalledTimes(1));
    resolveSend();
    await waitFor(() => expect(screen.getByRole('button', { name: 'Send' })).not.toBeDisabled());
    unmount();

    // 3. Revoking bridge.canMessage mid-flight during updateModelContext must abort sendMessage
    let resolveMidFlightCtx!: () => void;
    const midCtx = vi.fn().mockImplementation(
      () =>
        new Promise<void>((res) => {
          resolveMidFlightCtx = res;
        }),
    );
    const midSend = vi.fn().mockResolvedValue(undefined);
    const midView = render(
      <ChatHandoffHarness bridge={makeBridge({ canMessage: true, updateModelContext: midCtx, sendMessage: midSend })} />,
    );
    fireEvent.click(screen.getByRole('button', { name: 'Send' }));
    midView.rerender(
      <ChatHandoffHarness bridge={makeBridge({ canMessage: false, updateModelContext: midCtx, sendMessage: midSend })} />,
    );
    resolveMidFlightCtx();
    await waitFor(() => expect(screen.getByRole('button', { name: 'Send' })).not.toBeDisabled());
    expect(midSend).not.toHaveBeenCalled();
    midView.unmount();

    // 4. Changing resetKey mid-flight clears busy/error, drops late rejection without unlocking a new epoch, and aborts sendMessage
    let rejectOldSend!: (err: unknown) => void;
    let resolveNewSend!: () => void;
    let sendCall = 0;
    const resetSend = vi.fn().mockImplementation(
      () =>
        new Promise<void>((res, rej) => {
          sendCall += 1;
          if (sendCall === 1) {
            rejectOldSend = rej;
          } else {
            resolveNewSend = res;
          }
        }),
    );
    const resetView = render(
      <ChatHandoffHarness bridge={makeBridge({ canUpdateContext: false, sendMessage: resetSend })} resetKey="demo" />,
    );
    fireEvent.click(screen.getByRole('button', { name: 'Send' }));
    await waitFor(() => expect(screen.getByRole('button', { name: 'Sending...' })).toBeDisabled());
    resetView.rerender(
      <ChatHandoffHarness bridge={makeBridge({ canUpdateContext: false, sendMessage: resetSend })} resetKey="live" />,
    );
    await waitFor(() => expect(screen.getByRole('button', { name: 'Send' })).not.toBeDisabled());

    // Start a new-epoch handoff before the old-epoch promise rejects; stale rejection must neither show alert nor clear new busyChat
    fireEvent.click(screen.getByRole('button', { name: 'Send' }));
    await waitFor(() => expect(screen.getByRole('button', { name: 'Sending...' })).toBeDisabled());
    await act(async () => {
      rejectOldSend('Late error from old mode');
      await Promise.resolve();
    });
    expect(screen.queryByRole('alert')).toBeNull();
    expect(screen.getByRole('button', { name: 'Sending...' })).toBeDisabled();
    await act(async () => {
      resolveNewSend();
      await Promise.resolve();
    });
    await waitFor(() => expect(screen.getByRole('button', { name: 'Send' })).not.toBeDisabled());
    resetView.unmount();

    // Changing resetKey mid-updateModelContext must abort sendMessage
    let resolveResetCtx!: () => void;
    const resetCtx = vi.fn().mockImplementation(
      () =>
        new Promise<void>((res) => {
          resolveResetCtx = res;
        }),
    );
    const resetCtxSend = vi.fn().mockResolvedValue(undefined);
    const resetCtxView = render(
      <ChatHandoffHarness bridge={makeBridge({ updateModelContext: resetCtx, sendMessage: resetCtxSend })} resetKey="demo" />,
    );
    fireEvent.click(screen.getByRole('button', { name: 'Send' }));
    resetCtxView.rerender(
      <ChatHandoffHarness bridge={makeBridge({ updateModelContext: resetCtx, sendMessage: resetCtxSend })} resetKey="live" />,
    );
    await act(async () => {
      resolveResetCtx();
      await Promise.resolve();
    });
    expect(resetCtxSend).not.toHaveBeenCalled();
    resetCtxView.unmount();

    // 5. Unmounting mid-flight during updateModelContext must NOT dispatch sendMessage
    let resolveUnmountedCtx!: () => void;
    const unmountCtx = vi.fn().mockImplementation(
      () =>
        new Promise<void>((res) => {
          resolveUnmountedCtx = res;
        }),
    );
    const unmountSend = vi.fn().mockResolvedValue(undefined);
    const unmountView = render(
      <ChatHandoffHarness bridge={makeBridge({ updateModelContext: unmountCtx, sendMessage: unmountSend })} />,
    );
    fireEvent.click(screen.getByRole('button', { name: 'Send' }));
    unmountView.unmount();
    resolveUnmountedCtx();
    await Promise.resolve();
    expect(unmountSend).not.toHaveBeenCalled();

    // 6. Plain string rejection and empty-message Error both surface non-empty alerts
    const strErrView = render(
      <ChatHandoffHarness bridge={makeBridge({ canUpdateContext: false, sendMessage: vi.fn().mockRejectedValue('Host busy') })} />,
    );
    fireEvent.click(screen.getByRole('button', { name: 'Send' }));
    await waitFor(() => expect(screen.getByRole('alert')).toHaveTextContent('Host busy'));
    strErrView.unmount();

    const emptyErrView = render(
      <ChatHandoffHarness bridge={makeBridge({ canUpdateContext: false, sendMessage: vi.fn().mockRejectedValue(new Error('')) })} />,
    );
    fireEvent.click(screen.getByRole('button', { name: 'Send' }));
    await waitFor(() => expect(screen.getByRole('alert')).toHaveTextContent('Failed to send message to chat.'));
    fireEvent.click(screen.getByRole('button', { name: 'Dismiss error' }));
    expect(screen.queryByRole('alert')).toBeNull();
    emptyErrView.unmount();
  });
});
