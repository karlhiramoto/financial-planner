import { describe, expect, it } from 'vitest';
import { EXPECTED_SERVER_API_VERSION, REQUIRED_APP_TOOLS } from '../App';
import {
  currentServerFields,
  dashboardStateResult,
  deferred,
  makeBridge,
  makeConnections,
  makeInstitution,
} from './fixtures';

describe('shared UI test fixtures', () => {
  it('makeBridge enables every capability and applies overrides', async () => {
    const bridge = makeBridge({ canMessage: false });
    expect(bridge.canMessage).toBe(false);
    expect(bridge.canOpenLinks).toBe(true);
    await expect(bridge.callServerTool('app_get_dashboard_state', {})).resolves.toEqual({});
  });

  it('makeConnections and makeInstitution build typed synthetic payloads', () => {
    const inst = makeInstitution({ id: 'syn_bank_es', country_group: 'ES' });
    const conns = makeConnections({ institutions: [inst] });
    expect(conns.institutions[0]).toMatchObject({ id: 'syn_bank_es', country_group: 'ES', enabled: true });
    expect(Object.keys(conns.country_groups)).toEqual(['GLOBAL', 'US', 'ES']);
    expect(makeConnections().institutions).toEqual([]);
  });

  it('dashboardStateResult carries the current server version and a copy of the tool list', () => {
    const result = dashboardStateResult({ net_worth: { total: 1 } }, { tab: 'analyst', currency: 'EUR' });
    expect(result).toMatchObject({
      active_tab: 'analyst',
      currency: 'EUR',
      server_api_version: EXPECTED_SERVER_API_VERSION,
      net_worth: { total: 1 },
    });
    expect(result.server_app_tools).toEqual([...REQUIRED_APP_TOOLS]);
    expect(currentServerFields().server_app_tools).not.toBe(REQUIRED_APP_TOOLS);
  });

  it('deferred exposes resolve and reject', async () => {
    const ok = deferred<number>();
    ok.resolve(7);
    await expect(ok.promise).resolves.toBe(7);
    const bad = deferred();
    bad.reject(new Error('nope'));
    await expect(bad.promise).rejects.toThrow('nope');
  });
});
