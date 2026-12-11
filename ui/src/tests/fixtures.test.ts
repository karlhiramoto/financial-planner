import { describe, expect, it } from 'vitest';
import {
  EXPECTED_SERVER_API_VERSION,
  REQUIRED_APP_TOOLS,
  detectStaleServerPayload,
} from '../App';
import {
  BACKUP_FILE,
  INSPECTION,
  currentServerFields,
  dashboardStateResult,
  deferred,
  makeBridge,
  makeConnections,
  makeInstitution,
} from './fixtures';

describe('shared UI test fixtures', () => {
  it('makeBridge enables every capability, applies overrides, and isolates mocks per call', async () => {
    const first = makeBridge({ canMessage: false });
    const second = makeBridge();
    expect(first.canMessage).toBe(false);
    expect(first.canUpdateContext).toBe(true);
    expect(first.canOpenLinks).toBe(true);
    expect(second.canMessage).toBe(true);
    expect(first.callServerTool).not.toBe(second.callServerTool);
    await expect(first.callServerTool('app_get_dashboard_state', {})).resolves.toEqual({});
    await expect(first.sendMessage('hi')).resolves.toBeUndefined();
    await expect(first.updateModelContext('ctx')).resolves.toBeUndefined();
    await expect(first.openLink('https://example.com')).resolves.toBeUndefined();
    expect(second.callServerTool).not.toHaveBeenCalled();
  });

  it('makeInstitution and makeConnections build isolated synthetic payloads and group institutions by country', () => {
    const instEs = makeInstitution({ id: 'syn_bank_es', country_group: 'ES' });
    const instUs = makeInstitution({ id: 'syn_broker_us', country_group: 'US' });
    expect(instEs.config).not.toBe(instUs.config);

    const conns = makeConnections({ institutions: [instEs, instUs] });
    expect(conns.institutions[0]).toMatchObject({ id: 'syn_bank_es', country_group: 'ES', enabled: true });
    expect(Object.keys(conns.country_groups)).toEqual(['GLOBAL', 'US', 'ES']);
    expect(conns.institutions_by_country).toEqual({ ES: [instEs], US: [instUs] });

    const explicitEmptyGroups = makeConnections({
      institutions: [instEs],
      institutions_by_country: {},
    });
    expect(explicitEmptyGroups.institutions_by_country).toEqual({});

    const empty = makeConnections();
    expect(empty.institutions).toEqual([]);
    expect(empty.institutions_by_country).toEqual({});
    expect(empty.country_groups).not.toBe(conns.country_groups);
  });

  it('dashboardStateResult matches app_get_dashboard_state wire shape without active_tab and supports overrides', () => {
    const defaults = dashboardStateResult();
    expect(defaults).toMatchObject({
      tab: 'overview',
      currency: 'USD',
      server_api_version: EXPECTED_SERVER_API_VERSION,
    });
    expect(defaults).not.toHaveProperty('active_tab');
    expect(detectStaleServerPayload(defaults, 'dashboard_state')).toBe('current');

    const result = dashboardStateResult({ net_worth: { total: 1 } }, { tab: 'analyst', currency: 'EUR' });
    expect(result).toMatchObject({
      tab: 'analyst',
      currency: 'EUR',
      server_api_version: EXPECTED_SERVER_API_VERSION,
      net_worth: { total: 1 },
    });
    expect(result).not.toHaveProperty('active_tab');
    expect(result.server_app_tools).toEqual([...REQUIRED_APP_TOOLS]);
    expect(result.server_app_tools).not.toBe(REQUIRED_APP_TOOLS);
    expect(currentServerFields().server_app_tools).not.toBe(REQUIRED_APP_TOOLS);

    const stale = dashboardStateResult({ server_api_version: EXPECTED_SERVER_API_VERSION - 1 });
    expect(stale.server_api_version).toBe(EXPECTED_SERVER_API_VERSION - 1);
    expect(detectStaleServerPayload(stale, 'dashboard_state')).toMatch(/older than this dashboard UI/i);
  });

  it('deferred stays pending until resolved or rejected (including void default)', async () => {
    const ok = deferred<number>();
    let settled = false;
    void ok.promise.then(() => {
      settled = true;
    });
    await Promise.resolve();
    expect(settled).toBe(false);
    ok.resolve(7);
    await expect(ok.promise).resolves.toBe(7);
    expect(settled).toBe(true);

    const empty = deferred();
    empty.resolve();
    await expect(empty.promise).resolves.toBeUndefined();

    const bad = deferred();
    bad.reject(new Error('nope'));
    await expect(bad.promise).rejects.toThrow('nope');
  });

  it('BACKUP_FILE and INSPECTION are deeply frozen synthetic backup fixtures', () => {
    expect(Object.isFrozen(BACKUP_FILE)).toBe(true);
    expect(Object.isFrozen(INSPECTION)).toBe(true);
    expect(Object.isFrozen(INSPECTION.pending_migrations)).toBe(true);
    expect(Object.isFrozen(INSPECTION.connections_preview)).toBe(true);
    expect(Object.isFrozen(INSPECTION.connections_preview.institutions)).toBe(true);
    expect(Object.isFrozen(INSPECTION.credential_setup_summary)).toBe(true);
    expect(Object.isFrozen(INSPECTION.warnings)).toBe(true);
    expect(BACKUP_FILE.filename).toBe('synthetic_backup.zip');
    expect(INSPECTION.filename).toBe(BACKUP_FILE.filename);
  });
});
