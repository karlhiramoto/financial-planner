import { expect, test } from './fixtures';
import { assertTabHealthy, mountDashboard } from './helpers';
import { TAB_LABELS } from '../src/lib/dashboardContract';
import type { TabId } from '../src/types';

test.describe('Claude Desktop surface', () => {
  test('opens from the inline card into a side panel that fits 320px on every tab', async ({ page }) => {
    const { frame } = await mountDashboard(page, { surface: 'claude_inline' });

    const card = frame.getByTestId('inline-summary-card');
    await expect(card).toContainText('$');
    await expect(card).toContainText('Demo Mode');
    await expect(frame.locator('.fp-shell')).toBeHidden();
    await expect(frame.getByRole('tablist')).toHaveCount(0);
    expect((await card.boundingBox())!.height).toBeLessThan(200);

    await card.getByRole('button', { name: 'Open dashboard' }).click();
    await expect(card).toHaveCount(0);
    await expect(frame.getByRole('tablist')).toBeVisible();
    await expect(frame.locator('#fp-tab-overview')).toBeFocused();

    // Size the iframe itself: the harness toolbar has its own minimum width.
    await page.locator('#fp-app-frame').evaluate((el) => {
      (el as HTMLElement).style.width = '320px';
    });
    for (const [tabId, label] of Object.entries(TAB_LABELS) as [TabId, string][]) {
      await frame.locator(`#fp-tab-${tabId}`).click();
      await assertTabHealthy(frame, tabId);
      const overflow = await frame
        .locator('html')
        .evaluate((el) => ({ scroll: el.scrollWidth, client: el.clientWidth }));
      expect(overflow.client, 'iframe is panel-sized').toBeLessThanOrEqual(320);
      expect.soft(overflow.scroll, `${label} overflows sideways`).toBeLessThanOrEqual(overflow.client);
      if (tabId === 'planning') {
        await frame.getByRole('button', { name: /Retirement Drawdown/i }).click();
        await expect(frame.locator('#fp-plan-strategy')).toBeVisible();
        const drawdownOverflow = await frame
          .locator('html')
          .evaluate((el) => ({ scroll: el.scrollWidth, client: el.clientWidth }));
        expect.soft(drawdownOverflow.scroll, 'Planning (Retirement Drawdown) overflows sideways').toBeLessThanOrEqual(
          drawdownOverflow.client,
        );
      }
    }

    // Opening Settings and collapsing back to clipped inline must close the top-layer <dialog>
    // so InlineSummaryCard never becomes inert in Chromium.
    await frame.getByTestId('open-settings-btn').click();
    await expect(frame.locator('dialog.fp-settings-dialog[open]')).toBeVisible();
    await page.locator('#fp-app-frame').evaluate((el) => {
      const iframe = el as HTMLIFrameElement;
      iframe.contentWindow?.postMessage(
        {
          jsonrpc: '2.0',
          method: 'ui/notifications/host-context-changed',
          params: {
            displayMode: 'inline',
            availableDisplayModes: ['inline', 'fullscreen'],
            containerDimensions: { width: 700, maxHeight: 500 },
          },
        },
        '*',
      );
    });
    await expect(card).toBeVisible();
    await expect(frame.locator('dialog.fp-settings-dialog[open]')).toHaveCount(0);
    await card.getByRole('button', { name: 'Open dashboard' }).click();
    await expect(frame.getByRole('tablist')).toBeVisible();
  });
});
