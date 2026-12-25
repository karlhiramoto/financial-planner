import type { McpUiHostContext } from '@modelcontextprotocol/ext-apps';

export interface HostLayout {
  /** The host shows the view in the conversation and clips anything taller than `maxHeight`. */
  clippedInline: boolean;
  /** The host can move the view to a side panel or full screen. */
  canExpand: boolean;
}

export const DEFAULT_HOST_LAYOUT: HostLayout = { clippedInline: false, canExpand: false };

/**
 * Derives the layout from what the host reports, never from which host it is. `displayMode: 'inline'`
 * alone is not enough: panes that own their scrolling (e.g. Antigravity) report it without `maxHeight`.
 */
export function resolveHostLayout(ctx: McpUiHostContext | undefined): HostLayout {
  const size = ctx?.containerDimensions;
  const maxHeight = size && 'maxHeight' in size ? size.maxHeight : undefined;
  return {
    clippedInline:
      ctx?.displayMode === 'inline' && typeof maxHeight === 'number' && Number.isFinite(maxHeight) && maxHeight > 0,
    canExpand: ctx?.availableDisplayModes?.includes('fullscreen') ?? false,
  };
}
