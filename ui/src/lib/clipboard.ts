/**
 * Best-effort clipboard copy helper safe in sandboxed webview iframes.
 */
export async function copyTextToClipboard(text: string): Promise<boolean> {
  if (!text) return false;
  try {
    if (typeof navigator !== 'undefined' && navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(text);
      return true;
    }
  } catch {
    // Clipboard API may be blocked in sandboxed iframes; callers fall back to manual copy.
  }
  return false;
}
