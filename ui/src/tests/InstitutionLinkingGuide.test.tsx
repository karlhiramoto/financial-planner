import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import { App } from '../App';
import {
  CONNECTOR_TYPE_OPTIONS,
  getInstitutionLinkingGuide,
  normalizeInstitutionSlugPreview,
} from '../components/institutionGuides';
import { ConnectionsPayload, HostBridge } from '../types';

function makeBridge(overrides: Partial<HostBridge> = {}): HostBridge {
  return {
    canMessage: true,
    canUpdateContext: true,
    canOpenLinks: true,
    callServerTool: vi.fn(async () => ({})),
    sendMessage: vi.fn(async () => undefined),
    updateModelContext: vi.fn(async () => undefined),
    openLink: vi.fn(async () => undefined),
    ...overrides,
  };
}

function makeConnections(overrides: Partial<ConnectionsPayload> = {}): ConnectionsPayload {
  return {
    data_mode: 'demo',
    imports_dir: '/tmp/imports',
    ip_preflight_enabled: true,
    country_groups: {
      GLOBAL: { label: 'Global (No VPN Required)', expected_ip_countries: [] },
      US: { label: 'United States', expected_ip_countries: ['US'] },
      ES: { label: 'Spain / EU', expected_ip_countries: ['ES'] },
    },
    institutions: [
      {
        id: 'demo_ibkr',
        name: 'Demo Global Broker',
        connector_type: 'ibkr_flex',
        country_group: 'US',
        require_vpn_match: true,
        enabled: true,
        sync_cadence_hours: 24,
        last_synced_at: '2026-11-27T12:00:00Z',
        last_sync_status: 'ok',
        last_sync_error: null,
        consent_expires_at: null,
        portal_url: 'https://portal.example.com',
        config: { query_id: '123456' },
        is_fresh_24h: true,
        has_credentials: true,
      },
      {
        id: 'manual_pension',
        name: 'Manual Legacy Pension',
        connector_type: 'manual',
        country_group: 'EU',
        require_vpn_match: false,
        enabled: true,
        sync_cadence_hours: 24,
        last_synced_at: null,
        last_sync_status: null,
        last_sync_error: null,
        consent_expires_at: null,
        portal_url: null,
        config: {},
        is_fresh_24h: false,
        has_credentials: true,
      },
    ],
    institutions_by_country: {},
    shared_enable_banking: {
      has_private_key: false,
      has_app_id: false,
      ready: false,
    },
    gdrive_folders: [],
    gdrive_standalone_oauth_configured: false,
    recent_documents: [],
    ...overrides,
  };
}

describe('Institution Linking Guide (Add / Edit Institution explainer)', () => {
  it('updates contextual next-steps guide for every selectable connector type in Add Institution', () => {
    const bridge = makeBridge();
    render(
      <App
        testBridge={bridge}
        initialState={{
          active_tab: 'connections',
          currency: 'USD',
          connections: makeConnections(),
        }}
      />,
    );

    const addForm = screen.getByRole('form', { name: /Add Institution/i });
    const connectorSelect = within(addForm).getByLabelText(/Connector Type/i);

    const expectations: Array<{
      value: string;
      headingRe: RegExp;
      mustContain: RegExp[];
      setupUrl?: string;
    }> = [
      {
        value: 'ibkr_flex',
        headingRe: /Next Steps to Link: IBKR Flex Web Service/i,
        mustContain: [/Activity Flex Query/i, /Flex Token/i, /Query ID/i],
        setupUrl: 'https://portal.interactivebrokers.com',
      },
      {
        value: 'ibkr_mcp',
        headingRe: /Next Steps to Link: IBKR Official MCP/i,
        mustContain: [/api\.ibkr\.com\/v1\/api\/mcp-public/i, /oauth_token_json/i, /Autonomous Trading/i],
        setupUrl: 'https://portal.interactivebrokers.com',
      },
      {
        value: 'schwab_api',
        headingRe: /Next Steps to Link: Schwab Individual Developer API/i,
        mustContain: [/developer\.schwab\.com/i, /oauth_token_json/i, /client_id/i, /client_secret/i],
        setupUrl: 'https://developer.schwab.com',
      },
      {
        value: 'schwab_mcp',
        headingRe: /Next Steps to Link: Schwab Official MCP/i,
        mustContain: [/Optional Remote MCP URL/i, /oauth_token_json/i, /Schwab Dev API \(GET-Only\)/i],
      },
      {
        value: 'robinhood_mcp',
        headingRe: /Next Steps to Link: Robinhood Official MCP/i,
        mustContain: [/agent\.robinhood\.com\/mcp\/trading/i, /oauth_token_json/i, /Never create or fund a Robinhood Agentic Account/i],
      },
      {
        value: 'enable_banking',
        headingRe: /Next Steps to Link: Enable Banking/i,
        mustContain: [/enablebanking\.com\/cp/i, /private_key_pem/i, /Authorize SCA/i, /180 days/i],
        setupUrl: 'https://enablebanking.com/cp/',
      },
      {
        value: 'simplefin',
        headingRe: /Next Steps to Link: SimpleFIN Bridge/i,
        mustContain: [/beta-bridge\.simplefin\.org/i, /setup_token/i, /access_url/i],
        setupUrl: 'https://beta-bridge.simplefin.org',
      },
      {
        value: 'teller',
        headingRe: /Next Steps to Link: Teller\.io/i,
        mustContain: [/teller\.io/i, /access_token/i, /cert_pem/i, /key_pem/i, /unencrypted PEM/i],
        setupUrl: 'https://teller.io',
      },
      {
        value: 'browser_fallback',
        headingRe: /Next Steps to Link: Browser Statement Download Portal/i,
        mustContain: [/no OS Keyring credential is needed/i, /\/tmp\/imports\/manual\/<your-slug>\//i, /OFX \/ QFX/i, /Never type or paste bank\/broker passwords/i],
      },
    ];

    expect(expectations.map((e) => e.value)).toEqual(CONNECTOR_TYPE_OPTIONS.map((o) => o.value));

    for (const item of expectations) {
      fireEvent.change(connectorSelect, { target: { value: item.value } });
      const guideRegion = within(addForm).getByRole('region', { name: item.headingRe });
      for (const re of item.mustContain) {
        expect(guideRegion).toHaveTextContent(re);
      }
      if (item.setupUrl) {
        const openBtn = within(guideRegion).getByRole('button', { name: /^Open /i });
        fireEvent.click(openBtn);
        expect(bridge.openLink).toHaveBeenLastCalledWith(item.setupUrl);
      } else {
        expect(within(guideRegion).queryByRole('button', { name: /^Open /i })).not.toBeInTheDocument();
      }
    }
  });

  it('interpolates normalized slug, warns on reserved shared slugs, and shows country/VPN mismatch tips dynamically', () => {
    render(
      <App
        testBridge={makeBridge()}
        initialState={{
          active_tab: 'connections',
          currency: 'USD',
          connections: makeConnections({ imports_dir: 'C:\\Users\\example\\imports' }),
        }}
      />,
    );

    const addForm = screen.getByRole('form', { name: /Add Institution/i });
    const slugInput = within(addForm).getByLabelText(/Institution Slug/i);
    const connectorSelect = within(addForm).getByLabelText(/Connector Type/i);
    const countrySelect = within(addForm).getByLabelText(/Country \/ VPN Group/i);

    // Selecting Enable Banking while Country is still US surfaces EU country tip
    fireEvent.change(connectorSelect, { target: { value: 'enable_banking' } });
    let guideRegion = within(addForm).getByRole('region', { name: /Next Steps to Link: Enable Banking/i });
    expect(guideRegion).toHaveTextContent(/Country \/ VPN Group is currently US — switch it to ES or EU/i);

    // Switching Country to ES clears the country tip
    fireEvent.change(countrySelect, { target: { value: 'ES' } });
    expect(guideRegion).not.toHaveTextContent(/switch it to ES or EU/i);
    expect(guideRegion).toHaveTextContent(/Sync ES/i);

    // Typing reserved slug 'enable_banking' surfaces proactive reserved-slug warning
    // and keeps per-institution steps/shortcuts from targeting the reserved slug
    fireEvent.change(slugInput, { target: { value: 'Enable_Banking' } });
    expect(guideRegion).toHaveTextContent(/Slug enable_banking is reserved for shared OS Keyring credentials/i);
    expect(guideRegion).toHaveTextContent(/<your-slug>:session_id/i);
    expect(guideRegion).not.toHaveTextContent(/enable_banking:session_id/i);

    // On a per-institution connector (ibkr_flex), reserved slug does NOT pre-fill 'enable_banking'
    fireEvent.change(connectorSelect, { target: { value: 'ibkr_flex' } });
    const ibkrGuide = within(addForm).getByRole('region', { name: /Next Steps to Link: IBKR Flex Web Service/i });
    expect(ibkrGuide).toHaveTextContent(/Slug enable_banking is reserved/i);
    expect(ibkrGuide).toHaveTextContent(/under slug <your-slug> and field token/i);
    const credForm = screen.getByRole('form', { name: /Store Credential in OS Keyring/i });
    const credSlug = within(credForm).getByLabelText(/Credential Institution Slug/i) as HTMLInputElement;
    fireEvent.change(credSlug, { target: { value: 'stale_slug' } });
    fireEvent.click(within(ibkrGuide).getByRole('button', { name: /Pre-fill OS Keyring for field token/i }));
    expect(credSlug.value).toBe('');
    expect(document.activeElement).toBe(credSlug);

    // Switch back to enable_banking + type normal slug with spaces -> normalizes live and clears warning
    fireEvent.change(connectorSelect, { target: { value: 'enable_banking' } });
    guideRegion = within(addForm).getByRole('region', { name: /Next Steps to Link: Enable Banking/i });
    fireEvent.change(slugInput, { target: { value: 'Openbank ES' } });
    expect(guideRegion).not.toHaveTextContent(/reserved for shared OS Keyring credentials/i);
    expect(guideRegion).toHaveTextContent(/openbank_es:session_id/i);

    // Switching to simplefin while Country is ES shows US country tip AND consistent Sync US step
    fireEvent.change(connectorSelect, { target: { value: 'simplefin' } });
    guideRegion = within(addForm).getByRole('region', { name: /Next Steps to Link: SimpleFIN Bridge/i });
    expect(guideRegion).toHaveTextContent(/Country \/ VPN Group is currently ES — US brokers and banks typically belong in US/i);
    expect(guideRegion).toHaveTextContent(/Connect your US VPN \(if enabled\) and click Sync US/i);
    expect(guideRegion).not.toHaveTextContent(/click Sync ES/i);

    // Switching to browser_fallback interpolates Windows path separators cleanly
    fireEvent.change(connectorSelect, { target: { value: 'browser_fallback' } });
    guideRegion = within(addForm).getByRole('region', {
      name: /Next Steps to Link: Browser Statement Download Portal/i,
    });
    expect(guideRegion).toHaveTextContent('C:\\Users\\example\\imports\\manual\\openbank_es\\');
  });

  it('exits custom credential mode cleanly and ignores Pre-fill clicks while savingCredential is true (retaining focus via aria-disabled)', async () => {
    const deferredSave: { resolve?: (v: Record<string, unknown>) => void } = {};
    const callServerTool = vi.fn(async (name: string) => {
      if (name === 'app_store_credential') {
        return new Promise<Record<string, unknown>>((resolve) => {
          deferredSave.resolve = resolve;
        });
      }
      return { connections: makeConnections() };
    });

    render(
      <App
        testBridge={makeBridge({ callServerTool })}
        initialState={{
          active_tab: 'connections',
          currency: 'USD',
          connections: makeConnections(),
        }}
      />,
    );

    const addForm = screen.getByRole('form', { name: /Add Institution/i });
    const credForm = screen.getByRole('form', { name: /Store Credential in OS Keyring/i });
    fireEvent.change(within(addForm).getByLabelText(/Institution Slug/i), { target: { value: 'ibkr_main' } });

    // Enter Custom field mode with an uncommitted draft and revealed secret
    fireEvent.change(within(credForm).getByLabelText(/^Credential Field Name$/i), {
      target: { value: '__custom__' },
    });
    const customInput = within(credForm).getByLabelText(/Custom Credential Field Name/i);
    fireEvent.change(customInput, { target: { value: 'custom_secret_key' } });
    fireEvent.change(within(credForm).getByLabelText(/Secret Value/i), { target: { value: 'temp-val' } });
    fireEvent.click(within(credForm).getByRole('button', { name: /Show secret/i }));
    expect((within(credForm).getByLabelText(/Secret Value/i) as HTMLInputElement).type).toBe('text');

    // Clicking Pre-fill exits custom mode, unmounts custom input, clears & re-masks secret
    const prefillBtn = within(addForm).getByRole('button', {
      name: /Pre-fill OS Keyring for ibkr_main field token/i,
    });
    fireEvent.click(prefillBtn);
    await waitFor(() => {
      expect(within(credForm).queryByLabelText(/Custom Credential Field Name/i)).not.toBeInTheDocument();
      expect((within(credForm).getByLabelText(/^Credential Field Name$/i) as HTMLSelectElement).value).toBe('token');
      expect((within(credForm).getByLabelText(/Credential Institution Slug/i) as HTMLInputElement).value).toBe(
        'ibkr_main',
      );
      expect((within(credForm).getByLabelText(/Secret Value/i) as HTMLInputElement).value).toBe('');
      expect((within(credForm).getByLabelText(/Secret Value/i) as HTMLInputElement).type).toBe('password');
    });

    // Start saving a credential; while saving, Pre-fill button is aria-disabled (focusable) and ignores clicks
    fireEvent.change(within(credForm).getByLabelText(/Secret Value/i), { target: { value: 'real-flex-token' } });
    fireEvent.click(within(credForm).getByRole('button', { name: /Save to Keyring/i }));

    expect(prefillBtn).toHaveAttribute('aria-disabled', 'true');
    expect(prefillBtn).not.toBeDisabled();
    prefillBtn.focus();
    expect(document.activeElement).toBe(prefillBtn);

    // Switch Add Institution to schwab_api and try clicking an optional Pre-fill button mid-save -> ignored
    fireEvent.change(within(addForm).getByLabelText(/Connector Type/i), { target: { value: 'schwab_api' } });
    const clientIdBtn = within(addForm).getByRole('button', {
      name: /Pre-fill OS Keyring for ibkr_main field client_id \(optional\)/i,
    });
    expect(clientIdBtn).toHaveAttribute('aria-disabled', 'true');
    fireEvent.click(clientIdBtn);
    expect((within(credForm).getByLabelText(/^Credential Field Name$/i) as HTMLSelectElement).value).toBe('token');

    deferredSave.resolve?.({ status: 'stored', has_credentials: true });
    await waitFor(() => {
      expect(clientIdBtn).not.toHaveAttribute('aria-disabled', 'true');
    });
  });

  it('pre-fills OS Keyring slug & field safely, clears/re-masks secrets on switch, and focuses the right input', async () => {
    render(
      <App
        testBridge={makeBridge()}
        initialState={{
          active_tab: 'connections',
          currency: 'USD',
          connections: makeConnections(),
        }}
      />,
    );

    const addForm = screen.getByRole('form', { name: /Add Institution/i });
    const credForm = screen.getByRole('form', { name: /Store Credential in OS Keyring/i });

    // Seed an existing secret & reveal it under an older slug to verify cross-slug secret wipe & re-mask
    const credSlug = within(credForm).getByLabelText(/Credential Institution Slug/i) as HTMLInputElement;
    const credField = within(credForm).getByLabelText(/^Credential Field Name$/i) as HTMLSelectElement;
    const secretInput = within(credForm).getByLabelText(/Secret Value/i) as HTMLInputElement;
    fireEvent.change(credSlug, { target: { value: 'old_broker' } });
    fireEvent.change(secretInput, { target: { value: 'old-secret-do-not-leak' } });
    fireEvent.click(within(credForm).getByRole('button', { name: /Show secret/i }));
    expect(secretInput.type).toBe('text');

    // 1. Clicking Pre-fill with empty Add Institution slug clears stale credSlug & focuses credSlug
    fireEvent.click(within(addForm).getByRole('button', { name: /Pre-fill OS Keyring for field token/i }));
    await waitFor(() => {
      expect(credSlug.value).toBe('');
      expect(credField.value).toBe('token');
      expect((within(credForm).getByLabelText(/Secret Value/i) as HTMLInputElement).value).toBe('');
      expect((within(credForm).getByLabelText(/Secret Value/i) as HTMLInputElement).type).toBe('password');
      expect(document.activeElement).toBe(credSlug);
    });

    // 2. Typing a slug in Add Institution and clicking Pre-fill for schwab_api client_id populates slug+field & focuses Secret Value
    fireEvent.change(within(addForm).getByLabelText(/Institution Slug/i), { target: { value: 'My Schwab' } });
    fireEvent.change(within(addForm).getByLabelText(/Connector Type/i), { target: { value: 'schwab_api' } });
    fireEvent.click(
      within(addForm).getByRole('button', { name: /Pre-fill OS Keyring for my_schwab field client_id/i }),
    );
    await waitFor(() => {
      expect(credSlug.value).toBe('my_schwab');
      expect(credField.value).toBe('client_id');
      expect(document.activeElement).toBe(within(credForm).getByLabelText(/Secret Value/i));
    });

    // Preserve in-progress secret value if clicking the exact same shortcut again
    fireEvent.change(within(credForm).getByLabelText(/Secret Value/i), { target: { value: 'in-progress-client-id' } });
    fireEvent.click(
      within(addForm).getByRole('button', { name: /Pre-fill OS Keyring for my_schwab field client_id/i }),
    );
    expect((within(credForm).getByLabelText(/Secret Value/i) as HTMLInputElement).value).toBe('in-progress-client-id');

    // 3. Switching to Enable Banking and clicking Pre-fill for private_key_pem switches to PEM textarea, clears prior secret, and focuses textarea
    fireEvent.change(within(addForm).getByLabelText(/Connector Type/i), { target: { value: 'enable_banking' } });
    fireEvent.click(
      within(addForm).getByRole('button', { name: /Pre-fill OS Keyring for enable_banking field private_key_pem/i }),
    );
    await waitFor(() => {
      expect(credSlug.value).toBe('enable_banking');
      expect(credField.value).toBe('private_key_pem');
      const pemArea = within(credForm).getByLabelText(/Secret Value/i);
      expect(pemArea.tagName).toBe('TEXTAREA');
      expect((pemArea as HTMLTextAreaElement).value).toBe('');
      expect(document.activeElement).toBe(pemArea);
    });
  });

  it('adapts Enable Banking guidance to live shared_enable_banking readiness states and hides external links when canOpenLinks is false', () => {
    const readyGuide = getInstitutionLinkingGuide('enable_banking', {
      slug: 'openbank_es',
      countryGroup: 'ES',
      isEditing: false,
      sharedEnableBanking: { has_private_key: true, has_app_id: true, ready: true },
    });
    expect(readyGuide.steps[0].map((s) => (typeof s === 'string' ? s : 'code' in s ? s.code : s.strong)).join('')).toMatch(
      /already stored in OS Keyring — skip shared key setup/i,
    );
    expect(readyGuide.keyringShortcuts.find((s) => s.field === 'app_id')?.alreadySet).toBe(true);
    expect(readyGuide.keyringShortcuts.find((s) => s.field === 'private_key_pem')?.alreadySet).toBe(true);

    const invalidAppIdGuide = getInstitutionLinkingGuide('enable_banking', {
      slug: 'openbank_es',
      countryGroup: 'ES',
      isEditing: false,
      sharedEnableBanking: { has_private_key: true, has_app_id: true, ready: false },
    });
    expect(
      invalidAppIdGuide.steps[0].map((s) => (typeof s === 'string' ? s : 'code' in s ? s.code : s.strong)).join(''),
    ).toMatch(/app_id looks invalid/i);
    expect(invalidAppIdGuide.keyringShortcuts.find((s) => s.field === 'app_id')?.alreadySet).toBe(false);
    expect(invalidAppIdGuide.keyringShortcuts.find((s) => s.field === 'private_key_pem')?.alreadySet).toBe(true);

    const missingKeyGuide = getInstitutionLinkingGuide('enable_banking', {
      slug: 'openbank_es',
      countryGroup: 'ES',
      isEditing: false,
      sharedEnableBanking: { has_private_key: false, has_app_id: true, ready: false },
    });
    expect(
      missingKeyGuide.steps[0].map((s) => (typeof s === 'string' ? s : 'code' in s ? s.code : s.strong)).join(''),
    ).toMatch(/uploading your RSA private_key_pem/i);

    const missingAppGuide = getInstitutionLinkingGuide('enable_banking', {
      slug: 'openbank_es',
      countryGroup: 'ES',
      isEditing: false,
      sharedEnableBanking: { has_private_key: true, has_app_id: false, ready: false },
    });
    expect(
      missingAppGuide.steps[0].map((s) => (typeof s === 'string' ? s : 'code' in s ? s.code : s.strong)).join(''),
    ).toMatch(/saving your Enable Banking app_id/i);

    // When bridge.canOpenLinks is false, no external Open button is rendered
    render(
      <App
        testBridge={makeBridge({ canOpenLinks: false })}
        initialState={{
          active_tab: 'connections',
          currency: 'USD',
          connections: makeConnections({
            shared_enable_banking: { has_private_key: true, has_app_id: true, ready: true },
          }),
        }}
      />,
    );

    const addForm = screen.getByRole('form', { name: /Add Institution/i });
    fireEvent.change(within(addForm).getByLabelText(/Connector Type/i), { target: { value: 'enable_banking' } });
    const guideRegion = within(addForm).getByRole('region', { name: /Next Steps to Link: Enable Banking/i });
    expect(guideRegion).toHaveTextContent(/\(set\)/i);
    expect(
      within(guideRegion).getByRole('button', {
        name: /Pre-fill OS Keyring for enable_banking field app_id \(already set\)/i,
      }),
    ).toBeInTheDocument();
    expect(
      within(guideRegion).getByRole('button', {
        name: /Pre-fill OS Keyring for enable_banking field redirect_url \(optional\)/i,
      }),
    ).toBeInTheDocument();
    expect(within(guideRegion).queryByRole('button', { name: /Open Enable Banking Control Panel/i })).not.toBeInTheDocument();
  });

  it('supports Edit mode copy, empty imports_dir fallback, gdrive OAuth parity, and non-Add connector types gracefully', () => {
    render(
      <App
        testBridge={makeBridge()}
        initialState={{
          active_tab: 'connections',
          currency: 'USD',
          connections: makeConnections(),
        }}
      />,
    );

    // Edit manual_pension (connector_type='manual', not in Add dropdown)
    fireEvent.click(screen.getByRole('button', { name: /Edit Manual Legacy Pension/i }));
    const editForm = screen.getByRole('form', { name: /Edit Institution/i });
    expect((within(editForm).getByLabelText(/Connector Type/i) as HTMLSelectElement).value).toBe('manual');
    const guideRegion = within(editForm).getByRole('region', { name: /Next Steps to Link: Manual Institution/i });
    expect(guideRegion).toHaveTextContent(/Save Changes/i);
    expect(guideRegion).toHaveTextContent(/without remote API polling/i);

    // Enable Banking Edit mode copy does not instruct entering a read-only slug or clearing per-bank App ID
    const ebEditGuide = getInstitutionLinkingGuide('enable_banking', {
      slug: 'openbank_es',
      countryGroup: 'ES',
      isEditing: true,
      sharedEnableBanking: { has_private_key: true, has_app_id: true, ready: true },
    });
    const ebStep2Text = ebEditGuide.steps[1]
      .map((s) => (typeof s === 'string' ? s : 'code' in s ? s.code : s.strong))
      .join('');
    expect(ebStep2Text).toMatch(/Verify Country ES or EU and click Save Changes/i);
    expect(ebStep2Text).not.toMatch(/Enter a per-bank slug/i);

    // browser_fallback with empty importsDir falls back to ${PLUGIN_DATA}/imports/manual/<slug>/
    const fallbackBrowserGuide = getInstitutionLinkingGuide('browser_fallback', {
      slug: 'my_401k',
      countryGroup: 'US',
      isEditing: false,
      importsDir: '',
    });
    const fallbackStep3 = fallbackBrowserGuide.steps[2]
      .map((s) => (typeof s === 'string' ? s : 'code' in s ? s.code : s.strong))
      .join('');
    expect(fallbackStep3).toContain('${PLUGIN_DATA}/imports/manual/my_401k/');

    // gdrive_folder reflects gdriveStandaloneOauthConfigured parity
    const gdriveGuide = getInstitutionLinkingGuide('gdrive_folder', {
      slug: 'drive_docs',
      countryGroup: 'GLOBAL',
      isEditing: true,
      gdriveStandaloneOauthConfigured: true,
    });
    expect(gdriveGuide.keyringShortcuts[0]?.alreadySet).toBe(true);

    // Pure fallback coverage for remaining connector types + unknown connector
    for (const extraType of ['gdrive_folder', 'sheets_bootstrap', 'market_data', 'future_connector']) {
      const guide = getInstitutionLinkingGuide(extraType, {
        slug: 'test_inst',
        countryGroup: 'GLOBAL',
        isEditing: true,
      });
      expect(guide.steps.length).toBeGreaterThan(0);
    }
    expect(normalizeInstitutionSlugPreview('  My Bank  ')).toBe('my_bank');
  });
});
