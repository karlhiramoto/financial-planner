import { expect, test } from '@playwright/test';
import type { TabId } from '../src/types';
import {
  StrictGuardHandle,
  assertRechartsRendered,
  assertTabHealthy,
  attachStrictGuards,
  mountDashboard,
  resetHarness,
  setVpnCountry,
} from './helpers';

const ALL_TABS: TabId[] = [
  'overview',
  'accounts',
  'allocation',
  'connections',
  'analyst',
  'tax',
  'spending',
  'real_estate',
  'planning',
];

let guards: StrictGuardHandle;

test.beforeEach(async ({ page, request }) => {
  await resetHarness(request, { mode: 'demo', seed_extras: false, ip_country: 'US' });
  guards = await attachStrictGuards(page);
});

test.afterEach(() => {
  guards.assertClean();
});

test.describe('Financial Planner — All-Tabs Demo E2E Suite', () => {
  test('1. Bootstrap handshake works identically in Push and Pull launch modes', async ({ page }) => {
    // Push launch: host calls open_financial_dashboard({}) and pushes ui/notifications/tool-result
    const pushMount = await mountDashboard(page, { launch: 'push', surface: 'aux_pane', theme: 'light' });
    await assertTabHealthy(pushMount.frame, 'overview');
    await expect(pushMount.frame.getByText('Read-Only', { exact: true })).toBeVisible();
    await expect(pushMount.frame.getByTestId('header-version-badge')).toHaveText(/^v\d+\.\d+\.\d+$/);
    await expect(pushMount.frame.getByTestId('header-update-badge')).toHaveCount(0);
    await expect(pushMount.frame.getByText('Demo Mode (Isolated)', { exact: true })).toBeVisible();
    await expect(pushMount.frame.locator('#fp-panel-overview')).toContainText('$1,833,488');

    const pushState = await pushMount.getState();
    expect(pushState.launch).toBe('push');
    expect(pushState.toolCalls.some((t) => t.name === 'open_financial_dashboard')).toBe(true);

    // Pull launch: host skips pushing tool-result; app falls back to app_get_dashboard_state
    const pullMount = await mountDashboard(page, { launch: 'pull', surface: 'aux_pane', theme: 'light' });
    await assertTabHealthy(pullMount.frame, 'overview');
    await expect(pullMount.frame.getByText('Read-Only', { exact: true })).toBeVisible();
    await expect(pullMount.frame.getByTestId('header-version-badge')).toHaveText(/^v\d+\.\d+\.\d+$/);
    await expect(pullMount.frame.getByTestId('header-update-badge')).toHaveCount(0);
    await expect(pullMount.frame.getByText('Demo Mode (Isolated)', { exact: true })).toBeVisible();
    await expect(pullMount.frame.locator('#fp-panel-overview')).toContainText('$1,833,488');

    const pullState = await pullMount.getState();
    expect(pullState.launch).toBe('pull');
    expect(pullState.toolCalls.some((t) => t.name === 'app_get_dashboard_state')).toBe(true);
    expect(pullState.toolCalls.some((t) => t.name === 'open_financial_dashboard')).toBe(false);
  });

  test('2. Overview tab renders 7 KPIs, 2 Recharts SVGs, USD/EUR toggle, and Discuss in Chat spy', async ({
    page,
  }) => {
    const { frame, getState, clearEvents } = await mountDashboard(page);
    await assertTabHealthy(frame, 'overview');

    const panel = frame.locator('#fp-panel-overview');
    for (const kpiTitle of [
      'Total Net Worth',
      'Brokers',
      'Retirement',
      'Cash & Banks',
      'Primary Residence Equity',
      'Rental RE Equity',
      'Total Debt',
    ]) {
      await expect(panel.locator('.fp-card-title', { hasText: kpiTitle }).first()).toBeVisible();
    }
    const legend = panel.getByRole('list', { name: 'Asset Mix legend' });
    await expect(legend).toContainText('Brokers');
    await expect(legend).toContainText('Retirement');

    await expect(panel).toContainText('$1,833,488');
    await expect(panel).toContainText('€1,608,323');
    await expect(panel).toContainText('EUR/USD 1.1400');
    await expect(panel).toContainText('Deduplicated shadow accounts excluded:');

    await assertRechartsRendered(frame, 2);

    // Toggle USD -> EUR and confirm converted KPI & chart title
    await frame.getByRole('button', { name: 'EUR (€)' }).click();
    await expect(frame.getByRole('button', { name: 'EUR (€)' })).toHaveAttribute('aria-pressed', 'true');
    await expect(panel.locator('.fp-kpi-value').first()).toHaveText('€1,608,323');
    await expect(panel).toContainText('Net Worth History (EUR)');
    await assertTabHealthy(frame, 'overview');

    // Discuss in Chat spy captures ui/update-model-context and ui/message
    await clearEvents();
    await frame.getByRole('button', { name: /Discuss in Chat/i }).click();
    await expect
      .poll(async () => {
        const s = await getState();
        return { ctx: s.modelContexts.length, msgs: s.messages.length };
      })
      .toEqual({ ctx: 1, msgs: 1 });

    const state = await getState();
    expect(state.modelContexts[0].text).toContain('Net Worth (EUR): €1,608,323');
    expect(state.messages[0].text).toContain('net worth breakdown');
  });

  test('3. Allocation tab renders BarChart, alerts, 6 categories, $15k recalc across 3 modes, and chat handoff', async ({
    page,
  }) => {
    const { frame, getState, clearEvents } = await mountDashboard(page);
    await frame.locator('#fp-tab-allocation').click();
    await assertTabHealthy(frame, 'allocation');

    const panel = frame.locator('#fp-panel-allocation');
    await expect(panel.getByText('No Orders Placed', { exact: true })).toBeVisible();
    await expect(panel).toContainText('Allocation Drift Alerts:');
    await expect(panel).toContainText('Concentration Alert (ACME):');
    await assertRechartsRendered(frame, 1);

    for (const cat of [
      'S&P 500',
      'US Fixed Income',
      'International Equity',
      'European Equity',
      'Growth',
      'REIT',
    ]) {
      await expect(panel.locator('table tbody')).toContainText(cat);
    }

    // Recalculate with $15,000 across cash_only -> tax_advantaged_first -> full_tax_aware
    const contribInput = frame.locator('#fp-rebal-contribution');
    const modeSelect = frame.locator('#fp-rebal-mode');
    const recalcBtn = frame.getByRole('button', { name: 'Recalculate Plan' });

    const initialHeaderText = await panel.locator('.fp-card', { hasText: 'Read-Only Rebalancing Action Checklist' }).innerText();

    await contribInput.fill('15000');
    await modeSelect.selectOption('cash_only');
    await clearEvents();
    await recalcBtn.click();
    await expect
      .poll(async () => {
        const calls = (await getState()).toolCalls;
        return calls.some(
          (c) =>
            c.name === 'app_get_dashboard_state' &&
            (c.arguments?.filters as Record<string, unknown> | undefined)?.contribution_usd === 15000 &&
            (c.arguments?.filters as Record<string, unknown> | undefined)?.mode === 'cash_only',
        );
      })
      .toBe(true);
    await expect(
      panel.locator('.fp-card', { hasText: 'Read-Only Rebalancing Action Checklist' }),
    ).not.toHaveText(initialHeaderText);
    await assertTabHealthy(frame, 'allocation');

    await modeSelect.selectOption('tax_advantaged_first');
    await clearEvents();
    await recalcBtn.click();
    await expect
      .poll(async () =>
        (await getState()).toolCalls.some(
          (c) =>
            c.name === 'app_get_dashboard_state' &&
            (c.arguments?.filters as Record<string, unknown> | undefined)?.mode === 'tax_advantaged_first',
        ),
      )
      .toBe(true);
    await assertTabHealthy(frame, 'allocation');

    await modeSelect.selectOption('full_tax_aware');
    await clearEvents();
    await recalcBtn.click();
    await expect
      .poll(async () =>
        (await getState()).toolCalls.some(
          (c) =>
            c.name === 'app_get_dashboard_state' &&
            (c.arguments?.filters as Record<string, unknown> | undefined)?.mode === 'full_tax_aware',
        ),
      )
      .toBe(true);
    await expect(panel.locator('table tbody')).toContainText('Sell');
    await assertTabHealthy(frame, 'allocation');

    // Discuss Plan in Chat
    await clearEvents();
    await frame.getByRole('button', { name: /Discuss Plan in Chat/i }).click();
    await expect
      .poll(async () => {
        const s = await getState();
        return { ctx: s.modelContexts.length, msgs: s.messages.length };
      })
      .toEqual({ ctx: 1, msgs: 1 });
    const state = await getState();
    expect(state.modelContexts[0].text).toContain('full_tax_aware');
    expect(state.messages[0].text).toContain('full_tax_aware');

    // Expandable category row reveals underlying holdings with inline category dropdown
    const euToggle = panel.getByRole('button', { name: /European Equity.*\(2\)/i });
    await expect(euToggle).toHaveAttribute('aria-expanded', 'false');
    await euToggle.click();
    await expect(euToggle).toHaveAttribute('aria-expanded', 'true');
    const euHoldingsTable = panel.getByRole('table', { name: 'Holdings in European Equity' });
    await expect(euHoldingsTable).toContainText('VGK');
    await expect(euHoldingsTable).toContainText('IEUR');
    await euToggle.click();
    await expect(euToggle).toHaveAttribute('aria-expanded', 'false');

    // Inline Target Allocation % Editor hydrates true drift bands (2 / 1.5, never hardcoded 5) and preserves them across save
    await clearEvents();
    await panel.getByRole('button', { name: /Edit Targets/i }).click();
    const targetEditor = panel.getByRole('region', { name: 'Edit Target Allocations' });
    await expect(targetEditor).toBeVisible();
    await expect(targetEditor.getByTestId('target-total-badge')).toContainText('Total: 100.0%');

    const readTargetDriftBands = async () => {
      const rows = targetEditor.locator('.fp-target-grid-row');
      const count = await rows.count();
      const map: Record<string, string> = {};
      for (let i = 0; i < count; i += 1) {
        const catVal = await rows.nth(i).getByLabel(`Target category row ${i + 1}`).inputValue();
        const driftVal = await rows.nth(i).getByLabel(`Abs drift band row ${i + 1}`).inputValue();
        map[catVal] = driftVal;
      }
      return map;
    };

    const bandsBefore = await readTargetDriftBands();
    expect(bandsBefore['S&P 500']).toBe('2');
    expect(bandsBefore['REIT']).toBe('1.5');

    await targetEditor.getByRole('button', { name: /Save Targets/i }).click();
    await expect
      .poll(async () => (await getState()).toolCalls.some((c) => c.name === 'app_save_profile_settings'))
      .toBe(true);
    await expect(panel.getByRole('region', { name: 'Edit Target Allocations' })).toHaveCount(0);

    // Re-open Edit Targets -> drift bands remain unchanged (2 / 1.5) and drift alerts remain intact
    await panel.getByRole('button', { name: /Edit Targets/i }).click();
    const bandsAfter = await readTargetDriftBands();
    expect(bandsAfter['S&P 500']).toBe('2');
    expect(bandsAfter['REIT']).toBe('1.5');
    await targetEditor.getByRole('button', { name: 'Close target allocation editor' }).click();
    await expect(panel.getByRole('region', { name: 'Edit Target Allocations' })).toHaveCount(0);
    await expect(panel).toContainText('Allocation Drift Alerts:');
    await assertTabHealthy(frame, 'allocation');
  });

  test('4. Connections tab verifies 7 institutions, Drive links, offline VPN sync, CRUD forms, Keyring, and Demo/Live round-trip', async ({
    page,
    request,
  }) => {
    const { frame, getState, clearEvents } = await mountDashboard(page);
    await frame.locator('#fp-tab-connections').click();
    await assertTabHealthy(frame, 'connections');

    const panel = frame.locator('#fp-panel-connections');
    await expect(panel).toContainText('Linked Financial Institutions (7)');
    const instCard = panel.locator('.fp-card', { hasText: 'Linked Financial Institutions' });
    const instTable = instCard.getByRole('table', { name: 'Linked Financial Institutions' });
    await expect(instTable.locator('tbody tr')).toHaveCount(7);

    // Clickable column-header sorting on Linked Financial Institutions
    await expect(instTable.getByRole('columnheader', { name: 'Country' })).toHaveAttribute('aria-sort', 'ascending');
    await expect(instTable.locator('tbody tr').first().locator('td').nth(0)).toHaveText('ES');
    await expect(instTable.locator('tbody tr').last().locator('td').nth(0)).toHaveText('US');

    await instTable.getByRole('button', { name: 'Country', exact: true }).click();
    await expect(instTable.getByRole('columnheader', { name: 'Country' })).toHaveAttribute('aria-sort', 'descending');
    await expect(instTable.locator('tbody tr').first().locator('td').nth(0)).toHaveText('US');
    await expect(instTable.locator('tbody tr').last().locator('td').nth(0)).toHaveText('ES');

    await instTable.getByRole('button', { name: 'Institution', exact: true }).click();
    await expect(instTable.getByRole('columnheader', { name: 'Country' })).toHaveAttribute('aria-sort', 'none');
    await expect(instTable.getByRole('columnheader', { name: 'Institution' })).toHaveAttribute(
      'aria-sort',
      'ascending',
    );
    await expect(instTable.locator('tbody tr').first().locator('td').nth(1)).toContainText(
      'Daily Market Prices, FX & Benchmarks',
    );
    await instTable.getByRole('button', { name: 'Institution', exact: true }).click();
    await expect(instTable.getByRole('columnheader', { name: 'Institution' })).toHaveAttribute(
      'aria-sort',
      'descending',
    );
    await expect(instTable.locator('tbody tr').last().locator('td').nth(1)).toContainText(
      'Daily Market Prices, FX & Benchmarks',
    );

    await instTable.getByRole('button', { name: 'Connector', exact: true }).click();
    await expect(instTable.getByRole('columnheader', { name: 'Connector' })).toHaveAttribute('aria-sort', 'ascending');
    await expect(instTable.locator('tbody tr').first().locator('td').nth(2)).toHaveText('enable_banking');
    await expect(instTable.locator('tbody tr').last().locator('td').nth(2)).toHaveText('simplefin');

    await instTable.getByRole('button', { name: 'Status', exact: true }).click();
    await expect(instTable.getByRole('columnheader', { name: 'Status' })).toHaveAttribute('aria-sort', 'ascending');
    await expect(instTable.locator('tbody tr').first().locator('td').nth(3)).toHaveText('pending');
    await instTable.getByRole('button', { name: 'Status', exact: true }).click();
    await expect(instTable.getByRole('columnheader', { name: 'Status' })).toHaveAttribute('aria-sort', 'descending');
    await expect(instTable.locator('tbody tr').last().locator('td').nth(3)).toHaveText('pending');

    await instTable.getByRole('button', { name: 'Freshness / Consent', exact: true }).click();
    await expect(instTable.getByRole('columnheader', { name: 'Freshness / Consent' })).toHaveAttribute(
      'aria-sort',
      'ascending',
    );
    await expect(instTable.locator('tbody tr').first().locator('td').nth(4)).toHaveText('Never');
    await instTable.getByRole('button', { name: 'Freshness / Consent', exact: true }).click();
    await expect(instTable.getByRole('columnheader', { name: 'Freshness / Consent' })).toHaveAttribute(
      'aria-sort',
      'descending',
    );
    await expect(instTable.locator('tbody tr').last().locator('td').nth(4)).toHaveText('Never');

    // Return to default Country ascending before continuing
    await instTable.getByRole('button', { name: 'Country', exact: true }).click();
    await expect(instTable.getByRole('columnheader', { name: 'Country' })).toHaveAttribute('aria-sort', 'ascending');

    // Linked demo Drive folder + recent AppFolio doc Open -> ui/open-link
    await expect(panel).toContainText('DEMO_FOLDER_RENTALS');
    await expect(panel).toContainText('Demo Rental Owner Statements');
    const docsCard = panel.locator('.fp-card', { hasText: 'Recent Ingested Documents & Provenance' });
    const appfolioRow = docsCard.locator('tbody tr', { hasText: 'Demo_Sunbelt_Owner_Statement.pdf' });
    await expect(appfolioRow).toBeVisible();

    await clearEvents();
    await appfolioRow.getByRole('button', { name: /Open/i }).click();
    await expect
      .poll(async () => (await getState()).openedLinks.map((l) => l.url))
      .toContain('https://drive.google.com/file/d/DEMO_DRIVE_FILE_001/view');

    // Offline VPN pre-flight: fresh (<24h) US sources skip cleanly without Force refresh
    // inside the sticky bottom Sync Status Drawer, then Force refresh under IP=DE triggers
    // VPN Blocked + vpn_mismatch badges, and switching IP=US recovers cleanly to Synced + ok.
    const syncCard = panel.locator('.fp-card', { hasText: 'VPN-Safe On-Demand Sync' });
    const syncDrawer = frame.getByTestId('sync-status-drawer');
    await setVpnCountry(request, 'DE');
    await frame.getByRole('button', { name: /Sync US/i }).click();
    await expect(syncDrawer).toHaveAttribute('data-sync-phase', 'completed');
    await expect(syncDrawer).toHaveAttribute('data-sync-tone', 'info');
    await expect(syncDrawer.locator('[role="status"]')).toContainText('all sources fresh (<24h)');
    await expect(syncDrawer.getByTestId('sync-detected-ip')).toHaveText('IP: DE');
    await expect(syncDrawer.getByTestId('sync-drawer-body')).toContainText('Skipped (<24h)');

    await frame.getByLabel(/Force refresh/i).check();
    await frame.getByRole('button', { name: /Sync US/i }).click();
    await expect(syncDrawer).toHaveAttribute('data-sync-phase', 'completed');
    await expect(syncDrawer).toHaveAttribute('data-sync-tone', 'danger');
    await expect(syncDrawer.locator('[role="alert"]')).toContainText('blocked by VPN');
    await expect(syncDrawer.getByTestId('sync-detected-ip')).toHaveText('IP: DE');
    await expect(syncDrawer.getByTestId('sync-drawer-body')).toContainText('VPN Blocked');
    await expect(instCard.locator('tbody tr', { hasText: 'Demo Global Broker' })).toContainText(
      'vpn_mismatch',
    );

    await setVpnCountry(request, 'US');
    await frame.getByRole('button', { name: /Sync US/i }).click();
    await expect(syncDrawer).toHaveAttribute('data-sync-phase', 'completed');
    await expect(syncDrawer).toHaveAttribute('data-sync-tone', 'ok');
    await expect(syncDrawer.locator('[role="status"]')).toContainText('Sync US complete');
    await expect(syncDrawer.getByTestId('sync-detected-ip')).toHaveText('IP: US');
    await expect(syncDrawer.getByTestId('sync-drawer-body')).toContainText('Synced');
    await expect(instCard.locator('tbody tr', { hasText: 'Demo Global Broker' })).toContainText('ok');

    // Per-row Sync on Demo Global Broker calls sync_sources(institution_ids=['demo_ibkr'])
    await clearEvents();
    const demoIbkrRow = instCard.locator('tbody tr', { hasText: 'Demo Global Broker' });
    await demoIbkrRow.getByRole('button', { name: 'Sync Demo Global Broker (IBKR Flex/MCP)' }).click();
    await expect(syncDrawer).toHaveAttribute('data-sync-phase', 'completed');
    await expect(syncDrawer.locator('[role="status"]')).toContainText(
      'Sync Demo Global Broker (IBKR Flex/MCP) complete',
    );
    await expect
      .poll(async () =>
        (await getState()).toolCalls.some(
          (c) =>
            c.name === 'sync_sources' &&
            !c.arguments?.country &&
            Array.isArray(c.arguments?.institution_ids) &&
            (c.arguments.institution_ids as string[]).length === 1 &&
            (c.arguments.institution_ids as string[]).includes('demo_ibkr'),
        ),
      )
      .toBe(true);

    // Re-run country sync so the multi-tab persistence test checks 'Sync US complete'
    await frame.getByRole('button', { name: /Sync US/i }).click();
    await expect(syncDrawer).toHaveAttribute('data-sync-phase', 'completed');
    await expect(syncDrawer.locator('[role="status"]')).toContainText('Sync US complete');

    // Sync Status Drawer persists across tab switches, collapses/expands, and dismisses cleanly
    await frame.getByRole('tab', { name: 'Overview' }).click();
    await assertTabHealthy(frame, 'overview');
    await expect(syncDrawer).toBeVisible();
    await expect(syncDrawer).toContainText('Sync US complete');
    await syncDrawer.getByRole('button', { name: 'Collapse sync details' }).click();
    await expect(syncDrawer.getByTestId('sync-drawer-body')).toHaveCount(0);
    await syncDrawer.getByRole('button', { name: 'Expand sync details' }).click();
    await expect(syncDrawer.getByTestId('sync-drawer-body')).toBeVisible();
    await syncDrawer.getByRole('button', { name: 'Dismiss sync status' }).click();
    await expect(syncDrawer).toHaveCount(0);
    await frame.getByRole('tab', { name: 'Connections' }).click();
    await assertTabHealthy(frame, 'connections');

    // Add Drive folder error surfacing on bad ID, then valid Add & Unlink
    const folderInput = frame.getByLabel('Google Drive folder URL or ID');
    const folderLabelInput = frame.getByLabel('Folder Label');
    const linkFolderBtn = frame.getByRole('button', { name: /Link Folder/i });

    await folderInput.fill('bad');
    await folderLabelInput.fill('Invalid Folder');
    await linkFolderBtn.click();
    await expect(syncCard.locator('[role="alert"]')).toContainText('Could not link Drive folder:');

    await folderInput.fill('https://drive.google.com/drive/folders/DEMO_FOLDER_E2E_123456');
    await folderLabelInput.fill('E2E Tax Statements');
    await frame.getByLabel('Statement Parser Hint').selectOption('tax_doc_pdf');
    await linkFolderBtn.click();
    await expect(syncCard.locator('[role="status"]')).toContainText('Google Drive statement folder linked');
    const newFolderRow = panel.locator('tbody tr', { hasText: 'DEMO_FOLDER_E2E_123456' });
    await expect(newFolderRow).toBeVisible();

    await newFolderRow.getByRole('button', { name: /Unlink/i }).click();
    await expect(syncCard.locator('[role="status"]')).toContainText(
      "Unlinked Google Drive folder 'DEMO_FOLDER_E2E_123456'",
    );
    await expect(panel.locator('tbody tr', { hasText: 'DEMO_FOLDER_E2E_123456' })).toHaveCount(0);

    // Add Institution contextual linking explainer updates dynamically per selected connector
    const addForm = frame.getByRole('form', { name: 'Add Institution' });
    const credForm = frame.getByRole('form', { name: 'Store Credential in OS Keyring' });
    await addForm.getByLabel('Connector Type').selectOption('enable_banking');
    await expect(
      addForm.getByRole('region', { name: /Next Steps to Link: Enable Banking/i }),
    ).toContainText('Authorize SCA');
    await addForm.getByLabel('Connector Type').selectOption('browser_fallback');
    await expect(
      addForm.getByRole('region', { name: /Next Steps to Link: Browser Statement Download Portal/i }),
    ).toContainText('no OS Keyring credential is needed');

    // Add Institution + Toggle Disable/Enable + Pre-fill Keyring shortcut
    await addForm.getByLabel('Institution Slug', { exact: true }).fill('e2e_test_ibkr');
    await addForm.getByLabel('Institution Display Name').fill('E2E Test Broker');
    await addForm.getByLabel('Connector Type').selectOption('ibkr_flex');
    const ibkrGuide = addForm.getByRole('region', { name: /Next Steps to Link: IBKR Flex Web Service/i });
    await expect(ibkrGuide).toContainText('e2e_test_ibkr');
    await ibkrGuide.getByRole('button', { name: /Pre-fill OS Keyring for e2e_test_ibkr field token/i }).click();
    await expect(credForm.getByLabel('Credential Institution Slug')).toHaveValue('e2e_test_ibkr');
    await expect(credForm.getByLabel('Credential Field Name')).toHaveValue('token');
    await expect(credForm.getByLabel('Secret Value')).toBeFocused();

    await addForm.getByLabel('Country / VPN Group').selectOption('US');
    await addForm.getByLabel('IBKR Flex Query ID').fill('998877');
    await addForm.getByRole('button', { name: /^Save$/i }).click();

    await expect(panel).toContainText('Linked Financial Institutions (8)');
    const newInstRow = instCard.locator('tbody tr', { hasText: 'E2E Test Broker' });
    await expect(newInstRow).toBeVisible();
    await expect(newInstRow).toContainText('Needs Setup');

    // Verify Auth column sorting surfaces Needs Setup first in asc and Ready first in desc
    await instTable.getByRole('button', { name: 'Auth', exact: true }).click();
    await expect(instTable.getByRole('columnheader', { name: 'Auth' })).toHaveAttribute('aria-sort', 'ascending');
    await expect(instTable.locator('tbody tr').first().locator('td').nth(5)).toHaveText('Needs Setup');
    await expect(instTable.locator('tbody tr').last().locator('td').nth(5)).toHaveText('Ready');
    await instTable.getByRole('button', { name: 'Auth', exact: true }).click();
    await expect(instTable.getByRole('columnheader', { name: 'Auth' })).toHaveAttribute('aria-sort', 'descending');
    await expect(instTable.locator('tbody tr').first().locator('td').nth(5)).toHaveText('Ready');
    await expect(instTable.locator('tbody tr').last().locator('td').nth(5)).toHaveText('Needs Setup');
    await expect(instTable.locator('tbody tr').last().locator('td').nth(1)).toContainText('E2E Test Broker');

    await newInstRow.getByRole('button', { name: 'Disable' }).click();
    await expect(newInstRow.getByRole('button', { name: 'Enable' })).toBeVisible();
    await newInstRow.getByRole('button', { name: 'Enable' }).click();
    await expect(newInstRow.getByRole('button', { name: 'Disable' })).toBeVisible();

    // Store Credential directly using the Pre-filled slug/field (verifying Save did not clobber them)
    await expect(credForm.getByLabel('Credential Institution Slug')).toHaveValue('e2e_test_ibkr');
    await expect(credForm.getByLabel('Credential Field Name')).toHaveValue('token');
    await credForm.getByLabel('Secret Value').fill('synthetic-e2e-token-value');
    await credForm.getByRole('button', { name: /Save to Keyring/i }).click();
    await expect(credForm.locator('[role="status"]')).toContainText(
      "Credential saved securely to OS Keyring for 'e2e_test_ibkr'",
    );
    await expect(newInstRow).toContainText('Ready');

    // Add browser_fallback portal -> Browser Sync sends external-browser prompt in aux_pane
    await addForm.getByLabel('Institution Slug', { exact: true }).fill('e2e_portal');
    await addForm.getByLabel('Institution Display Name').fill('E2E Browser Portal');
    await addForm.getByLabel('Connector Type').selectOption('browser_fallback');
    await addForm.getByLabel('Country / VPN Group').selectOption('US');
    await addForm.getByLabel('Optional Portal URL').fill('https://portal.example.com');
    await addForm.getByRole('button', { name: /^Save$/i }).click();

    const portalRow = instCard.locator('tbody tr', { hasText: 'E2E Browser Portal' });
    await expect(portalRow).toBeVisible();
    await clearEvents();
    await portalRow.getByRole('button', { name: 'Browser Sync for E2E Browser Portal' }).click();
    await expect
      .poll(async () =>
        (await getState()).messages.some(
          (m) =>
            !m.text.startsWith('/browser') &&
            m.text.includes('institution_id: e2e_portal') &&
            m.text.includes('external browser window by default'),
        ),
      )
      .toBe(true);

    await assertTabHealthy(frame, 'connections');

    // Database Backup, Export & Import round-trip inside Connections tab
    const backupSection = panel.locator('section', { hasText: 'Database Backup, Export & Import' });
    await expect(backupSection).toBeVisible();
    await backupSection.getByLabel('Optional Backup Label').fill('e2e_snap');
    await backupSection.getByRole('button', { name: /Create Export Backup/i }).click();
    await expect(backupSection).toContainText('e2e_snap.zip');
    await backupSection.getByRole('button', { name: 'Inspect' }).first().click();
    const preview = backupSection.getByLabel('Backup Inspection Preview');
    await expect(preview).toContainText('Schema v8 (Current)');
    await expect(preview).toContainText('Keys Required on This Computer');
    // Execute connections_only import round-trip inside Demo Mode
    await preview.getByLabel('Import Mode').selectOption('connections_only');
    await preview.getByRole('button', { name: /Import Connections & Config/i }).click();
    await expect(backupSection.getByLabel('Import Result Summary')).toContainText('connections_only');
    await expect(backupSection.getByLabel('Import Result Summary')).toContainText('Next Steps: Keys & Authorizations');
    await assertTabHealthy(frame, 'connections');

    // Switch to Live (empty onboarding) -> wait for BackupRestoreCard to finish switching to Live Ledger
    await frame.getByRole('button', { name: 'Switch to Live Ledger' }).click();
    await expect(frame.getByText('Demo Mode (Isolated)')).toHaveCount(0);
    await expect(backupSection).toContainText('Live Ledger');
    await expect(backupSection.getByRole('region', { name: 'Import Result Summary' })).toHaveCount(0);
    await backupSection.getByRole('button', { name: 'Inspect' }).first().click();
    await expect(backupSection.getByRole('region', { name: 'Backup Inspection Preview' })).toContainText(
      'exported from Demo Mode',
    );
    await expect(backupSection.getByRole('button', { name: /Restore Full Backup/i })).toBeDisabled();
    await backupSection.getByRole('button', { name: 'Close Preview' }).click();
    await frame.locator('#fp-tab-overview').click();
    await assertTabHealthy(frame, 'overview');
    await expect(frame.locator('#fp-panel-overview')).toContainText('Welcome to Financial Planner');

    await frame.getByRole('button', { name: /Load Isolated Demo Dataset/i }).click();
    await expect(frame.getByText('Demo Mode (Isolated)', { exact: true })).toBeVisible();
    await expect(frame.locator('#fp-panel-overview')).toContainText('$1,833,488');
    await assertTabHealthy(frame, 'overview');
  });

  test('5. Analyst tab verifies 6 KPIs, ACME alert, 2 charts, timeframes, benchmarks, USD/EUR, and chat handoff', async ({
    page,
  }) => {
    const { frame, getState, clearEvents } = await mountDashboard(page);
    await frame.locator('#fp-tab-analyst').click();
    await assertTabHealthy(frame, 'analyst');

    const panel = frame.locator('#fp-panel-analyst');
    for (const kpiTitle of [
      'Time-Weighted Return (TWR)',
      'Money-Weighted (XIRR)',
      'CAGR (Annualized)',
      'Sharpe / Sortino',
      'Max Drawdown',
      'Weighted MER / Yield',
    ]) {
      await expect(panel.locator('.fp-card-title', { hasText: kpiTitle }).first()).toBeVisible();
    }

    await expect(panel).toContainText('Single-Stock Concentration Alert');
    await expect(panel).toContainText('ACME');
    await assertRechartsRendered(frame, 2);
    await expect(panel).toContainText('Risk & Benchmark Comparison Table');
    await expect(panel).toContainText('Currency Exposure');
    await expect(panel).toContainText('Geography X-Ray');
    await expect(panel).toContainText('Sector X-Ray');
    await expect(panel).toContainText('Top Holdings X-Ray');

    // Timeframe switch: 1Y -> 3Y -> ALL
    const tfGroup = panel.getByRole('group', { name: 'Timeframe Selector' });
    await expect(tfGroup.getByRole('button', { name: '1Y' })).toHaveAttribute('aria-pressed', 'true');

    await tfGroup.getByRole('button', { name: '3Y' }).click();
    await expect(tfGroup.getByRole('button', { name: '3Y' })).toHaveAttribute('aria-pressed', 'true');
    await expect(panel).toContainText('3Y annualized');

    await tfGroup.getByRole('button', { name: 'ALL' }).click();
    await expect(tfGroup.getByRole('button', { name: 'ALL' })).toHaveAttribute('aria-pressed', 'true');
    await expect(panel).toContainText('ALL annualized');
    await assertTabHealthy(frame, 'analyst');

    // Toggle 60/40 and MSCI World benchmarks
    const benchGroup = panel.getByRole('group', { name: 'Benchmark Toggles' });
    await benchGroup.getByRole('button', { name: '60/40' }).click();
    await expect(benchGroup.getByRole('button', { name: '60/40' })).toHaveAttribute('aria-pressed', 'true');

    await benchGroup.getByRole('button', { name: 'MSCI World' }).click();
    await expect(benchGroup.getByRole('button', { name: 'MSCI World' })).toHaveAttribute('aria-pressed', 'true');

    const benchTable = panel.locator('.fp-card', { hasText: 'Risk & Benchmark Comparison Table' });
    await expect(benchTable).toContainText('60/40');
    await expect(benchTable).toContainText('MSCI / Total World (VT)');

    // USD -> EUR chart & display sync
    await frame.getByRole('button', { name: 'EUR (€)' }).click();
    await expect(panel).toContainText('Growth of 10,000 (EUR)');
    await expect(panel).toContainText('Display EUR');
    await assertRechartsRendered(frame, 2);

    // Discuss Analysis in Chat
    await clearEvents();
    await frame.getByRole('button', { name: /Discuss Analysis in Chat/i }).click();
    await expect
      .poll(async () => {
        const s = await getState();
        return { ctx: s.modelContexts.length, msgs: s.messages.length };
      })
      .toEqual({ ctx: 1, msgs: 1 });
    const state = await getState();
    expect(state.modelContexts[0].text).toContain('Portfolio Analyst (ALL, EUR');
    expect(state.messages[0].text).toContain('ALL portfolio performance');
  });

  test('6. Tax & TLH tab verifies VNQ/BND wash-sale conflict toggle, watchpoints, Roth/Gain/pack recalc, and 1099-DIV extras', async ({
    page,
    request,
  }) => {
    const { frame } = await mountDashboard(page);
    await frame.locator('#fp-tab-tax').click();
    await assertTabHealthy(frame, 'tax');

    const panel = frame.locator('#fp-panel-tax');
    for (const kpiTitle of [
      'Clean Harvestable Loss',
      'Est. Tax Savings',
      'Wash-Sale Blocked Lots',
      'YTD Dividends & Realized Gains',
      'Tax-Deferred Balance & RMD',
    ]) {
      await expect(panel.locator('.fp-card-title', { hasText: kpiTitle }).first()).toBeVisible();
    }

    const tlhCard = panel.locator('.fp-card', { hasText: 'Tax-Loss Harvesting Opportunities' });
    const vnqRow = tlhCard.locator('tbody tr', { hasText: 'VNQ' }).first();
    await expect(vnqRow).toContainText('Ready');

    const bndRow = tlhCard.locator('tbody tr', { hasText: 'BND' }).first();
    await expect(bndRow).toContainText('US 30d Blocked');
    await expect(bndRow).toContainText('ES 60d Blocked');

    // Rev. Rul. 2008-5 conflict expanded by default -> collapse -> expand
    await expect(tlhCard).toContainText('Rev. Rul. 2008-5');
    await tlhCard.getByRole('button', { name: 'Hide details for BND lot' }).click();
    await expect(tlhCard).not.toContainText('Rev. Rul. 2008-5');
    await tlhCard.getByRole('button', { name: 'Show details for BND lot' }).click();
    await expect(tlhCard).toContainText('Rev. Rul. 2008-5');

    // 3 triggered cross-border watchpoints + Asset Location Audit
    const wpCard = panel.locator('.fp-card', { hasText: 'Cross-Border Watchpoints' });
    await expect(wpCard).toContainText('3 Triggered');
    await expect(wpCard).toContainText('FBAR');
    await expect(wpCard).toContainText('PFIC');
    await expect(wpCard).toContainText('MODELO_720');
    await expect(panel.locator('.fp-card', { hasText: 'Asset Location Audit' }).locator('tbody tr').first()).toBeVisible();

    // Recalculate with Roth=25000, Gain Harvest=10000, Pack=US -> verify persists across EUR toggle
    await frame.locator('#fp-tax-residency').selectOption('US');
    await frame.locator('#fp-tax-roth').fill('25000');
    await frame.locator('#fp-tax-gain-target').fill('10000');
    await frame.getByRole('button', { name: 'Recalculate' }).click();

    await expect(panel).toContainText('Pack: US');
    await expect(panel.locator('.fp-card', { hasText: 'Roth Conversion Ladder' })).toContainText('$25,000');
    await expect(
      panel.locator('.fp-card', { hasText: 'Roth Conversion Ladder' }).locator('tbody tr').first(),
    ).toBeVisible();
    await expect(
      panel.locator('.fp-card', { hasText: 'Tax-Gain Harvesting Candidates' }),
    ).toContainText('Target: $10,000');
    await expect(
      panel.locator('.fp-card', { hasText: 'Tax-Gain Harvesting Candidates' }).locator('tbody tr').first(),
    ).toBeVisible();
    await expect(bndRow).not.toContainText('ES 60d Blocked');

    await frame.getByRole('button', { name: 'EUR (€)' }).click();
    await expect(panel).toContainText('Pack: US');
    await expect(panel.locator('.fp-card', { hasText: 'Roth Conversion Ladder' })).toContainText('€');
    await assertTabHealthy(frame, 'tax');

    // Extras seed: ingested 2026_Demo_1099-DIV.pdf row and ui/open-link
    await resetHarness(request, { mode: 'demo', seed_extras: true, ip_country: 'US' });
    const extrasMount = await mountDashboard(page, { tab: 'tax' });
    await assertTabHealthy(extrasMount.frame, 'tax');
    const taxFormsCard = extrasMount.frame
      .locator('#fp-panel-tax .fp-card', { hasText: 'Ingested 1099 / 1098 Statements' });
    const formRow = taxFormsCard.locator('tbody tr', { hasText: '2026_Demo_1099-DIV.pdf' });
    await expect(formRow).toBeVisible();
    await expect(formRow).toContainText('1099-DIV');

    await extrasMount.clearEvents();
    await formRow.getByRole('button', { name: /Open PDF/i }).click();
    await expect
      .poll(async () => (await extrasMount.getState()).openedLinks.map((l) => l.url))
      .toContain('https://drive.google.com/file/d/DEMO_DRIVE_1099_DIV/view');
  });

  test('7. Spending tab verifies KPIs, 2 BarCharts, windows, pending, transfers, search, rule CRUD, and Uncategorized triage', async ({
    page,
    request,
  }) => {
    const { frame, getState, clearEvents } = await mountDashboard(page);
    await frame.locator('#fp-tab-spending').click();
    await assertTabHealthy(frame, 'spending');

    const panel = frame.locator('#fp-panel-spending');
    for (const kpiTitle of [
      'Monthly Burn Rate',
      'Monthly Income',
      'Savings Rate',
      'Recurring Monthly',
      'Internal & FX Transfers Excluded',
    ]) {
      await expect(panel.locator('.fp-card-title', { hasText: kpiTitle }).first()).toBeVisible();
    }

    await assertRechartsRendered(frame, 2);
    await expect(panel.locator('.fp-card', { hasText: 'Recurring Subscriptions & Bills' })).toContainText(
      'Demo Cloud Hosting',
    );
    const ccyCard = panel.locator('.fp-card', { hasText: 'Spend by Currency' });
    await expect(ccyCard).toContainText('USD');
    await expect(ccyCard).toContainText('EUR');

    // Window switches: 30D -> 90D -> ALL + Include pending
    const winGroup = panel.getByRole('group', { name: 'Spending Window Selector' });
    await winGroup.getByRole('button', { name: '30D' }).click();
    await expect(winGroup.getByRole('button', { name: '30D' })).toHaveAttribute('aria-pressed', 'true');
    await winGroup.getByRole('button', { name: '90D' }).click();
    await expect(winGroup.getByRole('button', { name: '90D' })).toHaveAttribute('aria-pressed', 'true');
    await winGroup.getByRole('button', { name: 'ALL' }).click();
    await expect(winGroup.getByRole('button', { name: 'ALL' })).toHaveAttribute('aria-pressed', 'true');

    await clearEvents();
    await panel.getByLabel('Include pending').check();
    await expect
      .poll(async () =>
        (await getState()).toolCalls.some(
          (c) =>
            c.name === 'app_get_dashboard_state' &&
            (c.arguments?.filters as Record<string, unknown> | undefined)?.include_pending === true,
        ),
      )
      .toBe(true);
    await assertTabHealthy(frame, 'spending');

    // Show Internal Transfers reveals FX Wire Out / FX Wire In
    const txCard = panel.locator('.fp-card', { hasText: 'Transactions & Inline Category Rule Editor' });
    await expect(txCard.locator('tbody')).not.toContainText('FX Wire Out');
    await panel.getByLabel(/Show Internal Transfers/i).check();
    await expect(txCard.locator('tbody')).toContainText('FX Wire Out');
    await expect(txCard.locator('tbody')).toContainText('FX Wire In');
    await expect(txCard.locator('tbody')).toContainText('Internal / FX Transfer');

    // Search filtering
    const searchInput = panel.getByLabel('Search transactions');
    await searchInput.fill('Supermarket');
    await expect(txCard.locator('tbody')).toContainText('Demo Supermarket');
    await expect(txCard.locator('tbody')).not.toContainText('Demo Employer Payroll');
    await searchInput.fill('');

    // Per-row Create Rule prefill + Test preview + save via app_update_category_rule + active rule chip
    await txCard.getByRole('button', { name: 'Create Rule for Demo Supermarket' }).first().click();
    await expect(panel.getByLabel('Regex / Merchant Pattern')).toHaveValue('Demo Supermarket');
    await expect(panel.getByLabel('Category', { exact: true })).toHaveValue('Groceries');

    await panel.getByRole('button', { name: 'Test Rule Pattern' }).click();
    await expect(panel).toContainText(/Pattern preview/i);

    await panel.getByLabel('Category', { exact: true }).fill('Food & Groceries');
    await panel.getByLabel('Rule Transaction Type').selectOption('spend');
    await clearEvents();
    await panel.getByRole('button', { name: 'Save Rule', exact: true }).click();

    await expect
      .poll(async () => (await getState()).toolCalls.some((c) => c.name === 'app_update_category_rule'))
      .toBe(true);
    await expect(txCard.locator('[role="status"]')).toContainText("Saved rule 'Demo Supermarket'");
    await expect(panel.getByLabel('Active Category Rules')).toContainText('Demo Supermarket → Food & Groceries');
    await assertTabHealthy(frame, 'spending');

    // Extras seed: Uncategorized Spending Triage -> Save Rule -> Inline Override -> Rule Delete
    await resetHarness(request, { mode: 'demo', seed_extras: true, ip_country: 'US' });
    const extrasMount = await mountDashboard(page, { tab: 'spending' });
    await assertTabHealthy(extrasMount.frame, 'spending');

    const ePanel = extrasMount.frame.locator('#fp-panel-spending');
    const triage = ePanel.getByRole('region', { name: 'Uncategorized Spending Triage' });
    await expect(triage).toBeVisible();
    await expect(triage).toContainText('Demo Artisan Workshop');
    await expect(triage).toContainText('2 txs');
    await expect(triage).toContainText('Demo Bizum Friend Split');

    // 1. Save Rule from Triage for Demo Artisan Workshop -> Home Improvement
    await triage.getByLabel('Triage category for Demo Artisan Workshop').selectOption('Home Improvement');
    await triage.getByRole('button', { name: 'Save Rule for Demo Artisan Workshop' }).click();
    await expect(triage.locator('[role="status"]')).toContainText(
      "Saved rule 'Demo Artisan Workshop' → 'Home Improvement'",
    );
    await expect(triage.locator('.fp-triage-list')).not.toContainText('Demo Artisan Workshop');
    await expect(ePanel.getByLabel('Active Category Rules')).toContainText(
      'Demo Artisan Workshop → Home Improvement',
    );

    // 2. Filter Uncategorized Only -> inline categorize remaining uncategorized demo transactions
    await ePanel.getByRole('button', { name: /Uncategorized Only/i }).click();
    const eTxCard = ePanel.locator('.fp-card', { hasText: 'Transactions & Inline Category Rule Editor' });
    await expect(eTxCard.locator('tbody')).toContainText('Demo Bizum Friend Split');
    await eTxCard.getByLabel('Category for Demo Bizum Friend Split').selectOption('Gifts & Donations');
    await expect(eTxCard.locator('tbody')).toContainText('Demo Neighborhood Co-op');
    await eTxCard.getByLabel('Category for Demo Neighborhood Co-op').selectOption('Groceries');

    // Triage disappears once 100% categorized and Uncategorized filter offers 1-click Show All Transactions
    await expect(ePanel.getByRole('region', { name: 'Uncategorized Spending Triage' })).toHaveCount(0);
    await expect(eTxCard).toContainText('100% Categorized');
    await expect(eTxCard.getByRole('button', { name: 'Show All Transactions' })).toBeVisible();

    // 3. Delete Demo Artisan Workshop rule with inline confirmation -> recategorizes those 2 txs back to Uncategorized
    //    without resurrecting stale triageFeedback from step 1
    const rulesBox = ePanel.getByLabel('Active Category Rules');
    await rulesBox.getByRole('button', { name: 'Delete rule Demo Artisan Workshop' }).click();
    await rulesBox.getByRole('button', { name: 'Confirm delete rule Demo Artisan Workshop' }).click();
    await expect(rulesBox).not.toContainText('Demo Artisan Workshop');
    const remountedTriage = ePanel.getByRole('region', { name: 'Uncategorized Spending Triage' });
    await expect(remountedTriage).toContainText('Demo Artisan Workshop');
    await expect(remountedTriage).not.toContainText("Saved rule 'Demo Artisan Workshop'");
    await assertTabHealthy(extrasMount.frame, 'spending');
  });

  test('8. Real Estate tab verifies Primary Residence isolation, rentals, Checksum OK, Drive PDF open-link, USD/EUR, and chat', async ({
    page,
  }) => {
    const { frame, getState, clearEvents } = await mountDashboard(page);
    await frame.locator('#fp-tab-real_estate').click();
    await assertTabHealthy(frame, 'real_estate');

    const panel = frame.locator('#fp-panel-real_estate');
    for (const kpiTitle of [
      'Total Real Estate Value',
      'Total Mortgage Debt',
      'Primary Residence Equity',
      'Rental Equity',
      'Rental Annual NOI & Cap Rate',
      'Rental Net Cash Flow & ROE',
    ]) {
      await expect(panel.locator('.fp-card-title', { hasText: kpiTitle }).first()).toBeVisible();
    }

    await expect(panel.getByText('Primary Residence — Excluded from Rental NOI')).toBeVisible();
    const primaryCard = panel.locator('.fp-card', { hasText: 'Primary Residence (1)' });
    await expect(primaryCard).toContainText('Demo Primary Residence (Coast)');
    await expect(primaryCard).toContainText('EUR');
    await expect(primaryCard).toContainText(/\d{4}-\d{2}-\d{2}/);

    const rentalsCard = panel.locator('.fp-card', { hasText: 'Rental Properties (2)' });
    const managedCard = rentalsCard.locator('.fp-alert', { hasText: 'Demo Sunbelt Single-Family Rental' });
    await expect(managedCard).toContainText('Managed (appfolio)');
    await expect(managedCard).toContainText('Owner Statements');
    await expect(managedCard).toContainText('Checksum OK');

    const selfManagedCard = rentalsCard.locator('.fp-alert', { hasText: 'Demo City Apartment Rental' });
    await expect(selfManagedCard).toContainText('Self-Managed');
    await expect(selfManagedCard).toContainText('Estimated Targets');

    // Every property-card table wrapper fits without horizontal overflow at desktop width
    const tableOverflows = await panel.locator('.fp-property-card .fp-table-wrap').evaluateAll((els) =>
      els
        .filter((el) => el.getBoundingClientRect().width > 0)
        .map((el) => ({ scrollWidth: el.scrollWidth, clientWidth: el.clientWidth })),
    );
    expect(tableOverflows.length).toBeGreaterThan(0);
    for (const { scrollWidth, clientWidth } of tableOverflows) {
      expect(scrollWidth).toBeLessThanOrEqual(clientWidth);
    }

    // Portals panel, Period selector, and Expense Breakdown visible
    await expect(panel).toContainText('Real Estate Portals (3)');
    await expect(panel).toContainText('Demo Sunbelt Property Manager (AppFolio)');
    await panel.getByRole('button', { name: 'ALL', exact: true }).click();
    await expect(panel).toContainText('Period ALL');
    await panel.getByRole('button', { name: 'TTM', exact: true }).click();
    await expect(panel).toContainText('Period TTM');
    await expect(managedCard).toContainText('Annual History (Schedule E Summary)');

    // Live CRUD round-trip: Add Property -> verify persisted -> 2-step inline Delete -> restored to 2 rentals
    await panel.getByRole('button', { name: /Add Property/i }).click();
    const addPropForm = panel.getByRole('form', { name: /Add Property/i });
    await addPropForm.getByLabel('Property Display Name').fill('E2E Test Duplex');
    await addPropForm.getByLabel('Estimated Value').fill('310000');
    await addPropForm.getByLabel('Monthly Rent Target').fill('2400');
    await addPropForm.getByRole('button', { name: /Create Property/i }).click();
    await expect(panel).toContainText('Rental Properties (3)');
    await expect(panel).toContainText('E2E Test Duplex');

    await panel.getByRole('button', { name: 'Delete property E2E Test Duplex' }).click();
    await panel.getByRole('button', { name: 'Confirm Delete' }).click();
    await expect(panel).toContainText('Rental Properties (2)');
    await expect(panel.getByRole('status')).toContainText("Deleted property 'E2E Test Duplex'");
    await expect(rentalsCard).not.toContainText('E2E Test Duplex');

    // Click Drive source PDF -> ui/open-link
    await clearEvents();
    await managedCard.getByRole('button', { name: /Demo_Sunbelt_Owner_Statement\.pdf/i }).click();
    await expect
      .poll(async () => (await getState()).openedLinks.map((l) => l.url))
      .toContain('https://drive.google.com/file/d/DEMO_DRIVE_FILE_001/view');

    // USD -> EUR conversion
    await frame.getByRole('button', { name: 'EUR (€)' }).click();
    await expect(panel).toContainText('Display EUR');
    await expect(panel.locator('.fp-kpi-value').first()).toContainText('€');
    await assertTabHealthy(frame, 'real_estate');

    // Discuss Real Estate in Chat
    await clearEvents();
    await frame.getByRole('button', { name: /Discuss Real Estate in Chat/i }).click();
    await expect
      .poll(async () => {
        const s = await getState();
        return { ctx: s.modelContexts.length, msgs: s.messages.length };
      })
      .toEqual({ ctx: 1, msgs: 1 });
    const state = await getState();
    expect(state.modelContexts[0].text).toContain('Real Estate Summary (EUR');
    expect(state.messages[0].text).toContain('real estate portfolio');
  });

  test('9. Planning tab verifies Accumulation recalc, Drawdown Monte Carlo charts/stress tests, recalc, and client-side validation', async ({
    page,
  }) => {
    const { frame, getState, clearEvents } = await mountDashboard(page);
    await frame.locator('#fp-tab-planning').click();
    await assertTabHealthy(frame, 'planning');

    const panel = frame.locator('#fp-panel-planning');
    await expect(panel.getByRole('button', { name: /Working Years Accumulation/i })).toHaveAttribute(
      'aria-pressed',
      'true',
    );

    for (const kpiTitle of [
      'Current Investable',
      'FI Target (Net of Rental)',
      'Years to FI / FI Age',
      'Coast-FI Target',
      'Emergency Fund',
    ]) {
      await expect(panel.locator('.fp-card-title', { hasText: kpiTitle }).first()).toBeVisible();
    }

    await expect(panel).toContainText('Monthly Surplus Savings Waterfall');
    await expect(panel).toContainText('Mortgage Paydown vs. Invest Comparison');
    await expect(panel).toContainText('RSU / Single-Stock Diversification Schedule');
    await expect(panel).toContainText('ACME');
    await assertRechartsRendered(frame, 1);

    // Recalculate Accumulation with 4500 surplus and 500 extra mortgage
    await frame.locator('#fp-plan-surplus').fill('4500');
    await frame.locator('#fp-plan-extra-mtg').fill('500');
    await panel.getByRole('button', { name: 'Recalculate' }).click();
    await expect(panel).toContainText('Surplus: $4,500/mo');
    await expect(panel).toContainText('Extra $500/mo');
    await assertTabHealthy(frame, 'planning');

    // Switch to Retirement Drawdown
    await panel.getByRole('button', { name: /Retirement Drawdown/i }).click();
    await expect(panel.getByRole('button', { name: /Retirement Drawdown/i })).toHaveAttribute(
      'aria-pressed',
      'true',
    );
    await assertTabHealthy(frame, 'planning');

    for (const kpiTitle of [
      'Success Probability',
      'Median Ending Balance (p50)',
      'p10 Ending Balance',
      'Initial Withdrawal Rate',
      'Stressed FX & Payoffs',
    ]) {
      await expect(panel.locator('.fp-card-title', { hasText: kpiTitle }).first()).toBeVisible();
    }

    await expect(panel).toContainText('Mortgage Payoff Cash-Flow Inflection Points:');
    await assertRechartsRendered(frame, 2);

    // Strategy Explainer & Safe Withdrawal Rate Guide render and 1-click Apply recalculates Annual Spend
    const strategyExplainer = panel.getByTestId('strategy-explainer');
    await expect(strategyExplainer).toContainText('Guardrails (Guyton-Klinger)');
    const swrGuide = panel.getByTestId('drawdown-swr-guide');
    await expect(swrGuide).toContainText('Balanced');
    await clearEvents();
    await swrGuide
      .getByRole('button', { name: /^Apply to Annual Spend — Balanced 90% safe annual spend$/i })
      .click();
    await expect
      .poll(async () =>
        (await getState()).toolCalls.some((c) => {
          const flt = c.arguments?.filters as Record<string, unknown> | undefined;
          return (
            c.name === 'app_get_dashboard_state' &&
            typeof flt?.annual_spend === 'number' &&
            flt.annual_spend > 0
          );
        }),
      )
      .toBe(true);
    await expect(
      swrGuide.getByRole('button', { name: /^Applied — Balanced 90% safe annual spend$/i }),
    ).toBeVisible();
    await assertTabHealthy(frame, 'planning');

    const stressCard = panel.locator('.fp-card', { hasText: 'Historical Sequence Stress Tests' });
    await expect(stressCard.locator('tbody tr')).toHaveCount(4);
    for (const yr of ['1966', '2000', '2008', '2022']) {
      await expect(stressCard.locator('tbody')).toContainText(yr);
    }

    // Yearly Drawdown & Tax Schedule table at bottom renders all 10 ordered columns, yearly rows, and totals footer
    const yearlyCard = panel.getByTestId('drawdown-yearly-card');
    await expect(yearlyCard).toBeVisible();
    const yearlyTable = yearlyCard.getByTestId('drawdown-yearly-table');
    await expect(yearlyTable.locator('thead th')).toHaveText([
      'Year',
      'Total Withdraw',
      'Taxable Brokerage',
      'Cash',
      'Private Pensions',
      'Govt Pension',
      'Rental Properties',
      'Other Investments',
      'Est. Cap Gains Tax',
      'Est. Income Tax',
    ]);
    expect(await yearlyTable.locator('tbody tr').count()).toBeGreaterThanOrEqual(30);
    await expect(yearlyTable.locator('tfoot tr')).toContainText('Total (');
    const footerBefore = await yearlyTable.locator('tfoot tr').innerText();

    // Edit Rental & Tax Assumptions from table opens Settings -> Planning, stays on Drawdown, & visibly recalculates totals
    await yearlyCard.getByTestId('drawdown-table-edit-assumptions-btn').click();
    const settingsDialog = frame.getByRole('dialog', { name: /Settings & Assumptions/i });
    await expect(settingsDialog).toBeVisible();
    await settingsDialog.getByLabel(/Rental Vacancy Rate/i).fill('15');
    await settingsDialog.getByLabel(/Maintenance & Repairs/i).fill('15');
    await settingsDialog.getByLabel(/Estimated Income Tax Rate/i).fill('30');
    await clearEvents();
    await settingsDialog.getByRole('button', { name: /Save Planning Assumptions/i }).click();
    await expect(settingsDialog.getByTestId('settings-saved')).toBeVisible();
    await expect
      .poll(async () =>
        (await getState()).toolCalls.some(
          (c) =>
            c.name === 'app_save_profile_settings' &&
            c.arguments?.section === 'planning_assumptions',
        ),
      )
      .toBe(true);
    await settingsDialog.getByRole('button', { name: /Close settings/i }).click();
    await expect(settingsDialog).toBeHidden();
    await expect(panel.getByRole('button', { name: /Retirement Drawdown/i })).toHaveAttribute('aria-pressed', 'true');
    await expect(yearlyCard.getByTestId('drawdown-assumptions-summary')).toContainText('Rental Vac 15%');
    await expect(yearlyCard.getByTestId('drawdown-assumptions-summary')).toContainText('Maint 15%');
    await expect(yearlyCard.getByTestId('drawdown-assumptions-summary')).toContainText('Income Tax 30%');
    await expect
      .poll(async () => yearlyTable.locator('tfoot tr').innerText())
      .not.toBe(footerBefore);
    await assertTabHealthy(frame, 'planning');

    // Recalculate Drawdown with vpw, -10 FX stress, 500 runs
    await frame.locator('#fp-plan-strategy').selectOption('vpw');
    await expect(strategyExplainer).toContainText('Annual Spend is not used by VPW');
    await frame.locator('#fp-plan-fx-stress').fill('-10');
    await frame.locator('#fp-plan-runs').fill('500');
    await clearEvents();
    await panel.getByRole('button', { name: 'Run Simulation' }).click();

    await expect
      .poll(async () =>
        (await getState()).toolCalls.some((c) => {
          const flt = c.arguments?.filters as Record<string, unknown> | undefined;
          return (
            c.name === 'app_get_dashboard_state' &&
            flt?.strategy === 'vpw' &&
            flt?.fx_stress_pct === -10 &&
            flt?.runs === 500
          );
        }),
      )
      .toBe(true);
    // 1.14 * 0.90 = 1.0260
    await expect(panel).toContainText('1.0260');
    await expect(panel.getByTestId('drawdown-swr-guide')).toContainText('Year-1 VPW Rate');
    await assertTabHealthy(frame, 'planning');

    // Client-side validation error: life_expectancy <= retirement_age (no server call)
    await clearEvents();
    await frame.locator('#fp-plan-ret-age').fill('65');
    await frame.locator('#fp-plan-life-exp').fill('60');
    await panel.getByRole('button', { name: 'Run Simulation' }).click();

    await expect(panel.locator('[role="alert"]')).toContainText(
      'Life expectancy must be greater than retirement age.',
    );
    expect((await getState()).toolCalls).toHaveLength(0);
  });

  test('10. Cross-cutting: ArrowRight keyboard cycling, live Light/Dark theme switch, and global surface mode', async ({
    page,
  }) => {
    const { frame, setTheme } = await mountDashboard(page, {
      surface: 'aux_pane',
      theme: 'light',
      launch: 'push',
    });
    await assertTabHealthy(frame, 'overview');

    // Cycle through all 9 tabs via ArrowRight keyboard navigation
    for (let i = 0; i < ALL_TABS.length; i += 1) {
      const currentTab = ALL_TABS[i];
      const nextTab = ALL_TABS[(i + 1) % ALL_TABS.length];
      await frame.locator(`#fp-tab-${currentTab}`).focus();
      await frame.locator(`#fp-tab-${currentTab}`).press('ArrowRight');
      await assertTabHealthy(frame, nextTab);
    }

    // Live Light <-> Dark theme switching via host-context-changed
    const htmlEl = frame.locator('html');
    const bodyEl = frame.locator('body');

    await expect(htmlEl).toHaveAttribute('data-theme', 'light');
    const lightBg = await bodyEl.evaluate((el) => getComputedStyle(el).backgroundColor);

    await setTheme('dark');
    await expect(htmlEl).toHaveAttribute('data-theme', 'dark');
    await expect
      .poll(async () => bodyEl.evaluate((el) => getComputedStyle(el).backgroundColor))
      .not.toBe(lightBg);

    await setTheme('light');
    await expect(htmlEl).toHaveAttribute('data-theme', 'light');
    await expect
      .poll(async () => bodyEl.evaluate((el) => getComputedStyle(el).backgroundColor))
      .toBe(lightBg);

    // Reload in surface=global: every chat-only button is hidden across all 9 tabs while data loads cleanly
    const globalMount = await mountDashboard(page, {
      surface: 'global',
      theme: 'light',
      launch: 'push',
    });

    for (const tabId of ALL_TABS) {
      await globalMount.frame.locator(`#fp-tab-${tabId}`).click();
      await assertTabHealthy(globalMount.frame, tabId);
      await expect(globalMount.frame.getByRole('button', { name: /Discuss .*in Chat/i })).toHaveCount(0);
      await expect(globalMount.frame.getByRole('button', { name: /Sync Drive Statements/i })).toHaveCount(0);
    }

    // In global surface, gdrive_folder Sync and Browser Sync open the inline copyable command helpers
    await globalMount.frame.locator('#fp-tab-connections').click();
    const globalConnPanel = globalMount.frame.locator('#fp-panel-connections');
    await globalConnPanel.getByRole('button', { name: 'Sync Demo Linked Google Drive Statements' }).click();
    const globalHelper = globalConnPanel.getByTestId('sync-helper-panel');
    await expect(globalHelper).toBeVisible();
    await expect(globalHelper.getByLabel('Google Drive sync command')).toHaveValue(/gdrive readonly/);
    await globalHelper.getByRole('button', { name: 'Copy Sync Command' }).click();
    await expect(globalHelper.locator('[role="status"]')).toContainText(/Drive sync command/i);
    await globalHelper.getByRole('button', { name: 'Close sync command helper' }).click();
    await expect(globalHelper).toHaveCount(0);

    const globalAddForm = globalConnPanel.getByRole('form', { name: 'Add Institution' });
    await globalAddForm.getByLabel('Institution Slug', { exact: true }).fill('global_portal');
    await globalAddForm.getByLabel('Institution Display Name').fill('Global Browser Portal');
    await globalAddForm.getByLabel('Connector Type').selectOption('browser_fallback');
    await globalAddForm.getByLabel('Country / VPN Group').selectOption('US');
    await globalAddForm.getByLabel('Optional Portal URL').fill('https://portal.example.com');
    await globalAddForm.getByRole('button', { name: /^Save$/i }).click();

    await globalConnPanel.getByRole('button', { name: 'Browser Sync for Global Browser Portal' }).click();
    await expect(globalHelper).toBeVisible();
    const globalBrowserCmd = globalHelper.getByLabel('Browser sync command');
    await expect(globalBrowserCmd).not.toHaveValue(/^\/browser/);
    await expect(globalBrowserCmd).toHaveValue(/external browser window by default/);
    await globalHelper.getByRole('button', { name: 'Close sync command helper' }).click();
    await expect(globalHelper).toHaveCount(0);
  });

  test('11. Accounts tab verifies Overview institution jump, per-broker holdings, per-bank tables, hide-$0 toggle, and inline nickname edit persistence', async ({
    page,
  }) => {
    const { frame, getState, clearEvents, setTheme } = await mountDashboard(page);
    await assertTabHealthy(frame, 'overview');

    // Overview renders clickable Accounts by Institution summary card; clicking Demo Global Broker under Brokers jumps to Accounts filtered to demo_ibkr + Brokers
    const overviewPanel = frame.locator('#fp-panel-overview');
    const instSummary = overviewPanel.getByRole('region', { name: 'Accounts by Institution' });
    await expect(instSummary).toBeVisible();
    await expect(instSummary.getByRole('group', { name: 'Retirement institutions' })).toContainText('Demo Global Broker');
    await instSummary
      .getByRole('group', { name: 'Broker institutions' })
      .getByRole('button', { name: /Demo Global Broker/i })
      .click();

    await assertTabHealthy(frame, 'accounts');
    const panel = frame.locator('#fp-panel-accounts');
    const instSelect = panel.getByLabel('Filter by Institution');
    await expect(instSelect).toHaveValue('demo_ibkr');
    await expect(panel).toContainText('Demo Taxable Brokerage');
    await expect(panel).not.toContainText('Demo Roth IRA');
    await expect(panel).toContainText('VOO');
    await expect(panel).not.toContainText('Demo US Checking');

    // Switch group filter to All -> Demo Roth IRA appears alongside Demo Taxable Brokerage
    await panel.getByRole('group', { name: /Account Group Filter/i }).getByRole('button', { name: 'All' }).click();
    await expect(panel).toContainText('Demo Roth IRA');

    // Clear institution filter -> Brokers, Retirement, and Banks & Cash sections all visible
    await instSelect.selectOption('');
    for (const brokerName of ['Demo Global Broker', 'Demo US Brokerage', 'Demo Retail Broker']) {
      await expect(panel.getByRole('region', { name: 'Brokers' })).toContainText(brokerName);
    }
    for (const retirementName of ['Demo Global Broker', 'Demo US Brokerage', 'Demo Euro Bank & Pension']) {
      await expect(panel.getByRole('region', { name: 'Retirement' })).toContainText(retirementName);
    }
    const banksSection = panel.getByRole('region', { name: 'Banks and Cash' });
    await expect(banksSection).toContainText('Demo US Bank & Credit Card');
    await expect(banksSection).toContainText('Demo US Checking');
    await expect(banksSection).toContainText('Demo US Travel Card');
    await expect(banksSection).toContainText('Demo Euro Bank & Pension');
    await expect(banksSection).toContainText('Demo Euro Checking');

    // Hide $0 accounts toggle works cleanly without hiding Demo EU Pension Fund ($0 cash, >$0 holdings)
    const hideZero = panel.getByLabel(/Hide \$0 accounts/i);
    await hideZero.check();
    await expect(panel).toContainText('Demo EU Pension Fund');
    await hideZero.uncheck();

    // Live ticker search filters directly to ACME inside Demo Equity Comp Account
    const searchBox = panel.getByLabel('Search accounts and holdings');
    await searchBox.fill('ACME');
    await expect(panel).toContainText('Demo Equity Comp Account');
    await expect(panel).not.toContainText('Demo US Checking');
    await searchBox.fill('');

    // Inline sync-safe nickname edit on Demo Euro Checking persists across tab switch
    await clearEvents();
    await panel.getByRole('button', { name: 'Edit account Demo Euro Checking' }).click();
    const editForm = panel.getByRole('form', { name: 'Edit account Demo Euro Checking' });
    await editForm.getByLabel('Custom Nickname').fill('Primary Euro Checking');
    await editForm.getByRole('button', { name: /^Save$/i }).click();

    await expect
      .poll(async () => (await getState()).toolCalls.some((c) => c.name === 'app_update_account'))
      .toBe(true);
    await expect(banksSection).toContainText('Primary Euro Checking');
    await expect(banksSection).toContainText('Synced: Demo Euro Checking');

    // Switch to Overview and back to Accounts -> custom nickname persists from SQLite
    await frame.locator('#fp-tab-overview').click();
    await assertTabHealthy(frame, 'overview');
    await frame.locator('#fp-tab-accounts').click();
    await assertTabHealthy(frame, 'accounts');
    await expect(panel.getByRole('region', { name: 'Banks and Cash' })).toContainText('Primary Euro Checking');

    // Inline sync-safe holding category override on QQQ -> Tech persists to Allocation and TickerCategoryManager
    await clearEvents();
    const qqqSelect = panel.getByLabel('Category for QQQ');
    await expect(qqqSelect).toHaveValue('Growth');
    await qqqSelect.selectOption('Tech');
    await expect
      .poll(async () => (await getState()).toolCalls.some((c) => c.name === 'app_set_ticker_category'))
      .toBe(true);
    await expect(panel.getByLabel('Category sync-locked for QQQ')).toBeVisible();

    // Manage Categories panel shows QQQ override with Manual badge
    await panel.getByRole('button', { name: /Manage Categories/i }).click();
    const catMgr = panel.getByRole('region', { name: 'Ticker Category Overrides' });
    await expect(catMgr).toBeVisible();
    await expect(catMgr.getByRole('table', { name: 'Saved ticker category overrides' })).toContainText('QQQ');
    await expect(catMgr.getByRole('table', { name: 'Saved ticker category overrides' })).toContainText('Manual');
    await catMgr.getByRole('button', { name: 'Close ticker category manager' }).click();

    // Switch to Allocation tab -> verify QQQ override persists in Tech category holdings sub-table
    await frame.locator('#fp-tab-allocation').click();
    await assertTabHealthy(frame, 'allocation');
    const allocPanel = frame.locator('#fp-panel-allocation');
    const techToggle = allocPanel.getByRole('button', { name: /Tech.*\(1\)/i });
    await expect(techToggle).toBeVisible();
    await techToggle.click();
    await expect(allocPanel.getByRole('table', { name: 'Holdings in Tech' })).toContainText('QQQ');

    // Return to Accounts and reset QQQ back to automatic classification
    await frame.locator('#fp-tab-accounts').click();
    await assertTabHealthy(frame, 'accounts');
    await panel.getByRole('button', { name: 'Reset QQQ category to auto' }).click();
    await expect(panel.getByLabel('Category sync-locked for QQQ')).toHaveCount(0);

    // Dark theme renders cleanly on Accounts tab
    await setTheme('dark');
    await expect(frame.locator('html')).toHaveAttribute('data-theme', 'dark');
    await assertTabHealthy(frame, 'accounts');

    // Toggle USD -> EUR on Accounts tab and verify converted EUR formatting
    await frame.getByRole('button', { name: 'EUR (€)' }).click();
    await expect(frame.getByRole('button', { name: 'EUR (€)' })).toHaveAttribute('aria-pressed', 'true');
    await expect(panel).toContainText('Value (EUR)');
    await expect(panel.locator('.fp-kpi-value').first()).toContainText('€');
    await assertTabHealthy(frame, 'accounts');

    // Discuss Accounts in Chat spy captures model context + user message
    await clearEvents();
    await panel.getByRole('button', { name: /Discuss Accounts in Chat/i }).click();
    await expect
      .poll(async () => {
        const s = await getState();
        return { ctx: s.modelContexts.length, msgs: s.messages.length };
      })
      .toEqual({ ctx: 1, msgs: 1 });
    const state = await getState();
    expect(state.modelContexts[0].text).toContain('Accounts & Holdings Overview');
    expect(state.messages[0].text).toContain('per-broker and retirement holdings');
  });
});
