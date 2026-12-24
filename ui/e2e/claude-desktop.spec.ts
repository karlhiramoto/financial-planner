import { expect, test } from './fixtures';
import { assertTabHealthy, mountDashboard, resetHarness } from './helpers';
import { TAB_LABELS } from '../src/lib/dashboardContract';
import type { TabId } from '../src/types';

test.describe('Claude Desktop surface', () => {
  test('opens from the inline card into a side panel that fits 320px on every tab', async ({ page, request }) => {
    await resetHarness(request);
    const { frame } = await mountDashboard(page, { surface: 'claude_inline' });

    const card = frame.getByTestId('inline-summary-card');
    await expect(card).toContainText('$');
    await expect(frame.getByRole('tablist')).toHaveCount(0);
    expect((await card.boundingBox())!.height).toBeLessThan(200);

    await card.getByRole('button', { name: 'Open dashboard' }).click();
    await expect(frame.getByRole('tablist')).toBeVisible();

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
    }
  });
});
