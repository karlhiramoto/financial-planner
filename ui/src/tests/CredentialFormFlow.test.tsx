/**
 * Characterization tests for the Connections tab's "Store API Token in OS Keyring" form: slug,
 * known or custom field (trimmed commit on blur/Enter), masked secret, PEM text with a local file
 * picker, Undo and Clear, PEM read cancellation (newer file, typing, Clear, Undo, unmount, reader
 * abort), the save (trimmed payload, validation, busy guards, tab-banner and form-feedback clears),
 * linking-guide and credential-checklist Pre-fill, and the data-mode / Load Demo re-mask. File reads
 * go through a stub `FileReader` so each test controls when a read settles. ConnectionsTab is
 * rendered directly so each test controls the bridge, `onRefresh`, and the connections payload.
 */
import { act, fireEvent, render, screen, within } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { ConnectionsTab } from '../components/ConnectionsTab';
import type { ConnectionsPayload, CredentialChecklistItem, HostBridge } from '../types';
import { deferred, makeBridge, makeConnections, makeInstitution } from './fixtures';

const FORM = 'Store Credential in OS Keyring';
const MAX_BYTES = 256 * 1024;

function pem(label: string, body = 'U1lOVEhFVElD'): string {
  return `-----BEGIN ${label}-----\n${body}\n-----END ${label}-----`;
}
const VALID_PEM = pem('TEST KEY');
const ENCRYPTED_PEM = pem('ENCRYPTED TEST KEY');
const enc = (text: string): Uint8Array => new TextEncoder().encode(text);

class FakeReader {
  static instances: FakeReader[] = [];
  result: ArrayBuffer | null = null;
  error: Error | null = null;
  aborted = false;
  onload: (() => void) | null = null;
  onerror: (() => void) | null = null;
  onabort: (() => void) | null = null;
  constructor() {
    FakeReader.instances.push(this);
  }
  readAsArrayBuffer(): void {}
  /** Like a reader that already finished: records the call and fires nothing. */
  abort(): void {
    this.aborted = true;
  }
  load(bytes: Uint8Array): void {
    // Copy into this realm: TextEncoder output can come from another realm's ArrayBuffer.
    this.result = Uint8Array.from(bytes).buffer;
    this.onload?.();
  }
  fail(message = 'Synthetic disk error'): void {
    this.error = new Error(message);
    this.onerror?.();
  }
  fireAbort(): void {
    this.onabort?.();
  }
}

/** A File-like object without `arrayBuffer`, so `readFileBytes` takes the FileReader path. */
function fakeFile(name: string, size = 64): File {
  return { name, size, type: 'application/x-pem-file' } as unknown as File;
}

function checklistItem(overrides: Partial<CredentialChecklistItem>): CredentialChecklistItem {
  return {
    key_id: 'synthetic_ck:token',
    scope: 'institution',
    connector_type: 'ibkr_flex',
    secret_id: 'synthetic_ck',
    field: 'token',
    required: true,
    status: 'missing',
    kind: 'keyring_key',
    action_type: 'prefill_keyring',
    portability: 'reusable',
    used_by_institutions: ['synthetic_ck'],
    institution_enabled: true,
    hint: 'Synthetic hint.',
    ...overrides,
  } as CredentialChecklistItem;
}

const CHECKLIST = [
  checklistItem({}),
  checklistItem({ key_id: 'synthetic_ck:private_key_pem', field: 'private_key_pem' }),
  checklistItem({ key_id: 'synthetic_ck:custom_pem', secret_id: 'synthetic_custom', field: 'custom_pem' }),
];

function connectionsFor(dataMode: 'demo' | 'live' = 'live'): ConnectionsPayload {
  return makeConnections({
    data_mode: dataMode,
    institutions: [
      makeInstitution({ id: 'plaid', name: 'Synthetic Reserved Id', connector_type: 'ibkr_flex', has_credentials: false }),
    ],
    credential_setup_checklist: CHECKLIST,
    credential_setup_summary: {
      total: 3,
      ready: 0,
      missing: 3,
      invalid: 0,
      config_missing: 0,
      info: 0,
      optional: 0,
      deprecated: 0,
      action_required: 3,
    },
  } as Partial<ConnectionsPayload>);
}

type ToolHandler = (name: string, args: Record<string, unknown>) => Promise<Record<string, unknown>>;

interface Harness {
  callServerTool: ReturnType<typeof vi.fn>;
  onRefresh: ReturnType<typeof vi.fn>;
  onLoadDemo: ReturnType<typeof vi.fn>;
  setMode: (mode: 'demo' | 'live') => void;
  unmount: () => void;
}

const defaultHandler: ToolHandler = async (name) => {
  if (name === 'app_add_gdrive_folder') throw new Error('Folder not shared');
  return {};
};

function renderTab(handler: ToolHandler = defaultHandler, bridgeOverrides: Partial<HostBridge> = {}): Harness {
  const callServerTool = vi.fn(async (name: string, args: Record<string, unknown> = {}) => handler(name, args));
  const bridge = makeBridge({ callServerTool, ...bridgeOverrides });
  const onRefresh = vi.fn(async () => {});
  const onLoadDemo = vi.fn(async () => {});
  const tab = (connections: ConnectionsPayload) => (
    <ConnectionsTab
      connections={connections}
      bridge={bridge}
      canSync
      syncPending={false}
      syncingCountry={null}
      onSyncCountry={vi.fn(async () => {})}
      onRefresh={onRefresh}
      onLoadDemo={onLoadDemo}
      onSwitchToLive={vi.fn(async () => {})}
    />
  );
  const { rerender, unmount } = render(tab(connectionsFor()));
  return { callServerTool, onRefresh, onLoadDemo, setMode: (mode) => rerender(tab(connectionsFor(mode))), unmount };
}

/** Routes `app_store_credential` through a deferred so a test can hold a save open. */
function renderWithPendingSave() {
  const save = deferred<Record<string, unknown>>();
  const h = renderTab(async (name, args) => (name === 'app_store_credential' ? save.promise : defaultHandler(name, args)));
  return { h, save };
}

function storeCalls(h: Harness): unknown[][] {
  return h.callServerTool.mock.calls.filter(([n]) => n === 'app_store_credential');
}

const form = (): HTMLElement => screen.getByRole('form', { name: FORM });
const slugInput = (): HTMLInputElement => within(form()).getByLabelText('Credential Institution Slug') as HTMLInputElement;
const fieldSelect = (): HTMLSelectElement => within(form()).getByLabelText('Credential Field Name') as HTMLSelectElement;
const customInput = (): HTMLInputElement => within(form()).getByLabelText('Custom Credential Field Name') as HTMLInputElement;
const secret = (): HTMLInputElement | HTMLTextAreaElement =>
  within(form()).getByLabelText('Secret Value') as HTMLInputElement | HTMLTextAreaElement;
const fileInput = (): HTMLInputElement => form().querySelector('input[type="file"]') as HTMLInputElement;
const fileLabel = (): HTMLLabelElement => fileInput().closest('label') as HTMLLabelElement;
const status = (): HTMLElement => within(form()).getByRole('status');
const alertBox = (): HTMLElement | null => within(form()).queryByRole('alert');
const saveButton = (): HTMLElement => within(form()).getByRole('button', { name: /Save to Keyring|Saving\.\.\./ });

function typeSlug(value: string): void {
  fireEvent.change(slugInput(), { target: { value } });
}
function chooseField(value: string): void {
  fireEvent.change(fieldSelect(), { target: { value } });
}
function typeSecret(value: string): void {
  fireEvent.change(secret(), { target: { value } });
}
function pick(file: File): void {
  fireEvent.change(fileInput(), { target: { files: [file] } });
}
async function submit(): Promise<void> {
  await act(async () => {
    fireEvent.submit(form());
  });
}
/** Picks a file and settles its stub read with the given bytes. */
async function loadFile(name: string, bytes: Uint8Array): Promise<void> {
  pick(fakeFile(name, bytes.length));
  const reader = FakeReader.instances[FakeReader.instances.length - 1];
  await act(async () => {
    reader.load(bytes);
  });
}
function lastReader(): FakeReader {
  return FakeReader.instances[FakeReader.instances.length - 1];
}

/** Shows a tab-level banner via a failed Drive link. */
async function showTabBanner(): Promise<void> {
  fireEvent.change(screen.getByLabelText('Google Drive folder URL or ID'), { target: { value: 'DEMO_FOLDER_CRED' } });
  await act(async () => {
    fireEvent.click(screen.getByRole('button', { name: /Link Folder/i }));
  });
  expect(screen.getByText('Could not link Drive folder: Folder not shared')).toBeInTheDocument();
}

function openLiveChecklist(): void {
  fireEvent.click(screen.getByRole('button', { name: /Show Current Machine Keys/ }));
}
function checklistPrefill(index: number): void {
  fireEvent.click(screen.getAllByRole('button', { name: 'Pre-fill Keyring' })[index]);
}

const REQUIRED_ERROR = 'Institution slug, field name, and a non-empty secret value are all required.';

beforeEach(() => {
  FakeReader.instances = [];
  vi.stubGlobal('FileReader', FakeReader);
});
afterEach(() => {
  vi.unstubAllGlobals();
});

describe('ConnectionsTab credential form: secret input and feedback', () => {
  it('shows the slug placeholder, masks the secret, and swaps the eye icon when revealed', () => {
    renderTab();
    expect(slugInput()).toHaveAttribute('placeholder', 'Institution slug (e.g. openbank_es)');
    expect(secret()).toHaveAttribute('type', 'password');
    const eye = within(form()).getByRole('button', { name: 'Show secret' });
    expect(eye).toHaveAttribute('aria-pressed', 'false');
    expect(eye.querySelector('svg.lucide-eye')).not.toBeNull();
    fireEvent.click(eye);
    expect(secret()).toHaveAttribute('type', 'text');
    expect(eye).toHaveAttribute('aria-pressed', 'true');
    expect(eye.querySelector('svg.lucide-eye-off')).not.toBeNull();
  });

  it('shows errors only as alerts, clears them when the secret is typed, and styles warnings', async () => {
    renderTab();
    await submit();
    expect(alertBox()).toHaveTextContent(REQUIRED_ERROR);
    expect(status()).toBeEmptyDOMElement();
    expect(secret()).toHaveAttribute('aria-invalid', 'true');
    typeSecret('x');
    expect(alertBox()).toBeNull();

    chooseField('private_key_pem');
    typeSecret('no markers here');
    const warn = status().firstElementChild as HTMLElement;
    expect(warn).toHaveClass('fp-alert', 'fp-alert--warn');
    typeSecret(VALID_PEM);
    expect(status()).toBeEmptyDOMElement();
  });

  it.each([
    ['a blank slug', '   ', 'token', 'tok'],
    ['a whitespace secret', 'synthetic_slug', 'token', '   '],
    ['a blank custom field', 'synthetic_slug', '__custom__', 'tok'],
  ])('rejects %s without calling the server', async (_label, slug, field, value) => {
    const h = renderTab();
    typeSlug(slug);
    chooseField(field);
    if (field === '__custom__') fireEvent.change(customInput(), { target: { value: '   ' } });
    typeSecret(value);
    await submit();
    expect(alertBox()).toHaveTextContent(REQUIRED_ERROR);
    expect(storeCalls(h)).toHaveLength(0);
  });

  it('rejects a secret over 256 KiB measured in UTF-8 bytes, not characters', async () => {
    const h = renderTab();
    typeSlug('synthetic_slug');
    typeSecret('\u00e9'.repeat(MAX_BYTES / 2 + 1));
    await submit();
    expect(alertBox()).toHaveTextContent('Secret value exceeds the 256 KB maximum supported size.');
    expect(storeCalls(h)).toHaveLength(0);
  });
});

describe('ConnectionsTab credential form: saving', () => {
  it('drops a save that settles after ConnectionsTab unmounts (shared mountedRef) without refreshing', async () => {
    const { h, save } = renderWithPendingSave();
    typeSlug('synthetic_slug');
    typeSecret('tok-unmount');
    await submit();
    expect(storeCalls(h)).toHaveLength(1);
    h.unmount();
    await act(async () => {
      save.resolve({});
    });
    expect(h.onRefresh).not.toHaveBeenCalled();
  });

  it('saves the trimmed slug and value, clears the tab banner, locks the form while saving, and reports the trimmed slug', async () => {
    const { h, save } = renderWithPendingSave();
    await showTabBanner();
    typeSlug('  synthetic_slug  ');
    typeSecret('  tok-123  ');
    fireEvent.click(within(form()).getByRole('button', { name: 'Show secret' }));
    await submit();

    expect(storeCalls(h)).toEqual([
      ['app_store_credential', { connector_id: 'synthetic_slug', field: 'token', value: 'tok-123' }],
    ]);
    expect(screen.queryByText('Could not link Drive folder: Folder not shared')).not.toBeInTheDocument();
    expect(saveButton()).toHaveTextContent('Saving...');
    expect(slugInput()).toHaveAttribute('readonly');

    // Locked while saving: a second submit, a field switch and the eye toggle are ignored
    await submit();
    chooseField('client_id');
    fireEvent.click(within(form()).getByRole('button', { name: 'Show secret' }));
    expect(storeCalls(h)).toHaveLength(1);
    expect(fieldSelect()).toHaveValue('token');
    expect(secret()).toHaveValue('  tok-123  ');
    expect(secret()).toHaveAttribute('type', 'text');

    await act(async () => {
      save.resolve({});
    });
    expect(status()).toHaveTextContent(
      "Credential saved securely to OS Keyring for 'synthetic_slug' (token) \u2014 never sent to chat or git.",
    );
    expect(secret()).toHaveValue('');
    expect(secret()).toHaveAttribute('type', 'password');
    expect(h.onRefresh).toHaveBeenCalledTimes(1);
    expect(saveButton()).toHaveTextContent('Save to Keyring');
  });

  it('clears an earlier form warning while the save is in flight', async () => {
    const { save } = renderWithPendingSave();
    typeSlug('synthetic_slug');
    chooseField('private_key_pem');
    typeSecret('no markers here');
    expect(status()).toHaveTextContent(/does not contain matching/);
    await submit();
    expect(status()).toBeEmptyDOMElement();
    await act(async () => {
      save.resolve({});
    });
  });

  it('saves an uncommitted custom field as its trimmed draft and commits it', async () => {
    const h = renderTab();
    typeSlug('synthetic_slug');
    chooseField('__custom__');
    fireEvent.change(customInput(), { target: { value: '  saved_pem  ' } });
    expect(secret().tagName).toBe('INPUT');
    typeSecret('tok-custom');
    await submit();
    expect(storeCalls(h)).toEqual([
      ['app_store_credential', { connector_id: 'synthetic_slug', field: 'saved_pem', value: 'tok-custom' }],
    ]);
    expect(secret().tagName).toBe('TEXTAREA');
  });

  it('strips a leading BOM from PEM text on save and rejects pasted control characters', async () => {
    const h = renderTab();
    typeSlug('synthetic_slug');
    chooseField('private_key_pem');
    typeSecret(`\uFEFF${VALID_PEM}`);
    await submit();
    expect(storeCalls(h)).toEqual([
      ['app_store_credential', { connector_id: 'synthetic_slug', field: 'private_key_pem', value: VALID_PEM }],
    ]);

    typeSecret(`${VALID_PEM}\u0007`);
    expect(alertBox()).toHaveTextContent('Pasted PEM contains binary or disallowed control characters.');
    await submit();
    expect(alertBox()).toHaveTextContent('PEM secret contains binary or disallowed control characters.');
    expect(storeCalls(h)).toHaveLength(1);
  });

  it('ignores PEM edits, file picks, Clear and Undo while saving, then drops the file badge and Undo on success', async () => {
    const { h, save } = renderWithPendingSave();
    typeSlug('synthetic_slug');
    chooseField('private_key_pem');
    typeSecret(pem('TEST KEY', 'UFJJT1I='));
    await loadFile('a.pem', enc(VALID_PEM));
    await submit();
    expect(storeCalls(h)).toHaveLength(1);

    typeSecret('edited while saving');
    pick(fakeFile('late.pem'));
    expect(FakeReader.instances).toHaveLength(1);
    fireEvent.click(within(form()).getByRole('button', { name: 'Undo PEM file replacement' }));
    fireEvent.click(within(form()).getByRole('button', { name: 'Clear PEM value' }));
    expect(secret()).toHaveValue(VALID_PEM);
    expect(within(form()).getByText(/^a\.pem \(/)).toBeInTheDocument();
    await act(async () => {
      save.resolve({});
    });
    // A successful save drops the file badge and the Undo of the replaced text
    expect(secret()).toHaveValue('');
    expect(within(form()).queryByText(/^a\.pem \(/)).not.toBeInTheDocument();
    expect(within(form()).queryByRole('button', { name: 'Undo PEM file replacement' })).not.toBeInTheDocument();
  });

  it('ignores custom-field commits while saving', async () => {
    const { save } = renderWithPendingSave();
    typeSlug('synthetic_slug');
    chooseField('__custom__');
    fireEvent.change(customInput(), { target: { value: 'plain_key' } });
    fireEvent.blur(customInput());
    typeSecret('tok');
    await submit();
    fireEvent.change(customInput(), { target: { value: 'late_pem' } });
    fireEvent.blur(customInput());
    expect(secret().tagName).toBe('INPUT');
    await act(async () => {
      save.resolve({});
    });
  });
});

describe('ConnectionsTab credential form: fields', () => {
  it('keeps the value when the same field is reselected', () => {
    renderTab();
    typeSecret('keep-me');
    chooseField('token');
    expect(secret()).toHaveValue('keep-me');
  });

  it('switching PEM fields clears the value, file badge, Undo and status', async () => {
    renderTab();
    chooseField('private_key_pem');
    typeSecret(pem('TEST KEY', 'UFJJT1I='));
    await loadFile('a.pem', enc(VALID_PEM));
    expect(within(form()).getByRole('button', { name: 'Undo PEM file replacement' })).toBeInTheDocument();
    expect(status()).toHaveTextContent(/^Replaced previous PEM text/);
    chooseField('cert_pem');
    expect(secret()).toHaveValue('');
    expect(within(form()).queryByText(/^a\.pem \(/)).not.toBeInTheDocument();
    expect(within(form()).queryByRole('button', { name: 'Undo PEM file replacement' })).not.toBeInTheDocument();
    expect(status()).toBeEmptyDOMElement();
  });

  it('commits a custom field on blur or Enter, ignores an unchanged re-commit, and re-masks on rename', () => {
    renderTab();
    chooseField('__custom__');
    fireEvent.change(customInput(), { target: { value: 'my_token' } });
    fireEvent.blur(customInput());
    typeSecret('tok');
    fireEvent.click(within(form()).getByRole('button', { name: 'Show secret' }));
    expect(secret()).toHaveAttribute('type', 'text');

    fireEvent.blur(customInput());
    expect(secret()).toHaveAttribute('type', 'text');

    fireEvent.change(customInput(), { target: { value: 'other_token' } });
    fireEvent.keyDown(customInput(), { key: 'Enter' });
    expect(secret()).toHaveAttribute('type', 'password');
    expect(secret()).toHaveValue('tok');

    fireEvent.change(customInput(), { target: { value: 'enter_pem' } });
    fireEvent.keyDown(customInput(), { key: 'Enter' });
    expect(secret().tagName).toBe('TEXTAREA');
    expect(secret()).toHaveValue('');
  });

  it('renaming one PEM custom field to another clears a loaded file', async () => {
    renderTab();
    chooseField('__custom__');
    fireEvent.change(customInput(), { target: { value: 'first_pem' } });
    fireEvent.blur(customInput());
    await loadFile('a.pem', enc(VALID_PEM));
    expect(within(form()).getByText(/^a\.pem \(/)).toBeInTheDocument();
    fireEvent.change(customInput(), { target: { value: 'second_pem' } });
    fireEvent.blur(customInput());
    expect(secret().tagName).toBe('TEXTAREA');
    expect(secret()).toHaveValue('');
    expect(within(form()).queryByText(/^a\.pem \(/)).not.toBeInTheDocument();
  });
});

describe('ConnectionsTab credential form: linking-guide Pre-fill', () => {
  it('keeps a reserved-looking slug when Pre-filling for the institution being edited', () => {
    renderTab();
    fireEvent.click(screen.getByRole('button', { name: 'Edit Synthetic Reserved Id' }));
    fireEvent.click(screen.getByRole('button', { name: /^Pre-fill OS Keyring for plaid field token/ }));
    expect(slugInput()).toHaveValue('plaid');
    expect(fieldSelect()).toHaveValue('token');
    expect(status()).toHaveTextContent(
      "Pre-filled OS Keyring for 'plaid' (token). Enter or select the secret value and click Save to Keyring.",
    );
    expect(document.activeElement).toBe(secret());
  });

  it('clears a reserved Keyring slug in any case or spacing and asks for the institution slug', () => {
    renderTab();
    typeSlug('  Plaid ');
    typeSecret('tok');
    fireEvent.click(screen.getByRole('button', { name: /^Pre-fill OS Keyring for field token/ }));
    expect(slugInput()).toHaveValue('');
    expect(secret()).toHaveValue('');
    expect(status()).toHaveTextContent(
      "Pre-filled field 'token'. Enter your institution slug (matching Add Institution) and secret value, then click Save to Keyring.",
    );
    expect(document.activeElement).toBe(slugInput());
  });

  it('leaves custom mode for a known field, clearing the value and the custom draft', () => {
    renderTab();
    typeSlug('synthetic_slug');
    chooseField('__custom__');
    fireEvent.change(customInput(), { target: { value: 'token' } });
    fireEvent.blur(customInput());
    typeSecret('tok');
    fireEvent.click(screen.getByRole('button', { name: /^Pre-fill OS Keyring for field token/ }));
    expect(fieldSelect()).toHaveValue('token');
    expect(secret()).toHaveValue('');
    expect(slugInput()).toHaveValue('synthetic_slug');
    chooseField('__custom__');
    expect(customInput()).toHaveValue('');
  });

  it('posts the hint for an unchanged slug and field only when the form has no value and no feedback', async () => {
    renderTab();
    typeSlug('synthetic_slug');
    const shortcut = () => screen.getByRole('button', { name: /^Pre-fill OS Keyring for field token/ });
    fireEvent.click(shortcut());
    expect(status()).toHaveTextContent("Pre-filled OS Keyring for 'synthetic_slug' (token).");

    await submit();
    expect(alertBox()).toHaveTextContent(REQUIRED_ERROR);
    fireEvent.click(shortcut());
    expect(alertBox()).toHaveTextContent(REQUIRED_ERROR);
    expect(status()).toBeEmptyDOMElement();
  });
});

describe('ConnectionsTab credential form: checklist Pre-fill', () => {
  it('sets the slug and field, clears the value, posts the hint, and focuses the secret or PEM input', () => {
    renderTab();
    typeSlug('other_slug');
    typeSecret('tok');
    fireEvent.click(within(form()).getByRole('button', { name: 'Show secret' }));
    openLiveChecklist();
    checklistPrefill(0);
    expect(slugInput()).toHaveValue('synthetic_ck');
    expect(fieldSelect()).toHaveValue('token');
    expect(secret()).toHaveValue('');
    expect(secret()).toHaveAttribute('type', 'password');
    expect(status()).toHaveTextContent(
      "Pre-filled OS Keyring for 'synthetic_ck' (token). Enter or select the value and click Save to Keyring.",
    );
    expect(document.activeElement).toBe(secret());

    checklistPrefill(1);
    expect(fieldSelect()).toHaveValue('private_key_pem');
    expect(secret().tagName).toBe('TEXTAREA');
    expect(document.activeElement).toBe(secret());
  });

  it('enters committed custom mode for an unknown field', () => {
    renderTab();
    openLiveChecklist();
    checklistPrefill(2);
    expect(slugInput()).toHaveValue('synthetic_custom');
    expect(fieldSelect()).toHaveValue('__custom__');
    expect(customInput()).toHaveValue('custom_pem');
    expect(secret().tagName).toBe('TEXTAREA');
  });

  it('is ignored while a save is in flight', async () => {
    const { save } = renderWithPendingSave();
    typeSlug('synthetic_slug');
    typeSecret('tok');
    await submit();
    openLiveChecklist();
    checklistPrefill(0);
    expect(slugInput()).toHaveValue('synthetic_slug');
    expect(secret()).toHaveValue('tok');
    await act(async () => {
      save.resolve({});
    });
  });
});

describe('ConnectionsTab credential form: PEM files', () => {
  it('shows the reading state, blocks Save, and clears earlier feedback until the read settles', async () => {
    const h = renderTab();
    typeSlug('synthetic_slug');
    chooseField('private_key_pem');
    typeSecret(VALID_PEM);
    pick(fakeFile('empty.pem', 0));
    expect(alertBox()).toHaveTextContent("Selected file 'empty.pem' is empty.");

    pick(fakeFile('a.pem', VALID_PEM.length));
    expect(alertBox()).toBeNull();
    expect(fileLabel()).toHaveTextContent('Reading PEM file...');
    expect(fileLabel()).toHaveAttribute('aria-busy', 'true');
    expect(fileInput()).toBeDisabled();
    expect(saveButton()).toHaveAttribute('aria-disabled', 'true');
    await submit();
    expect(storeCalls(h)).toHaveLength(0);

    await act(async () => {
      lastReader().load(enc(VALID_PEM));
    });
    expect(fileLabel()).toHaveTextContent('Select PEM File');
    expect(fileLabel()).not.toHaveAttribute('aria-busy');
    expect(fileInput()).not.toBeDisabled();
    expect(saveButton()).not.toHaveAttribute('aria-disabled');
    expect(secret()).toHaveValue(VALID_PEM);
  });

  it('rejects a file one byte over 256 KiB and reads one at the limit', () => {
    renderTab();
    chooseField('private_key_pem');
    pick(fakeFile('big.pem', MAX_BYTES + 1));
    expect(alertBox()).toHaveTextContent("Selected file 'big.pem' exceeds the 256 KB limit for PEM credentials.");
    expect(FakeReader.instances).toHaveLength(0);
    pick(fakeFile('edge.pem', MAX_BYTES));
    expect(FakeReader.instances).toHaveLength(1);
    expect(alertBox()).toBeNull();
  });

  it('names the file when it is not valid text', async () => {
    renderTab();
    chooseField('private_key_pem');
    await loadFile('cert.cer', new Uint8Array([0x30, 0x82, 0xc3, 0x28, 0xa0, 0xa1, 0xff]));
    expect(alertBox()).toHaveTextContent(
      "Selected file 'cert.cer' appears to be binary or invalid text (not a UTF-8/UTF-16 PEM file).",
    );
  });

  it('does not offer Undo over a whitespace-only value', async () => {
    renderTab();
    chooseField('private_key_pem');
    typeSecret('   ');
    await loadFile('a.pem', enc(VALID_PEM));
    expect(status()).toHaveTextContent(/^Loaded 'a\.pem' \(/);
    expect(within(form()).queryByRole('button', { name: 'Undo PEM file replacement' })).not.toBeInTheDocument();
  });

  it('a newer file aborts the older read and ignores its late result or error', async () => {
    // Defence in depth: the file input is disabled while a read is in flight, so only fireEvent reaches this path.
    renderTab();
    chooseField('private_key_pem');
    pick(fakeFile('old.pem'));
    const older = lastReader();
    pick(fakeFile('new.pem'));
    const newer = lastReader();
    expect(older.aborted).toBe(true);

    await act(async () => {
      older.fail();
    });
    expect(alertBox()).toBeNull();
    expect(fileLabel()).toHaveTextContent('Reading PEM file...');

    await act(async () => {
      newer.load(enc(VALID_PEM));
    });
    expect(within(form()).getByText(/^new\.pem \(/)).toBeInTheDocument();
    expect(fileLabel()).toHaveTextContent('Select PEM File');
  });

  it('a reader that aborts on its own ends the read silently', async () => {
    renderTab();
    chooseField('private_key_pem');
    pick(fakeFile('a.pem'));
    await act(async () => {
      lastReader().fireAbort();
    });
    expect(alertBox()).toBeNull();
    expect(fileLabel()).toHaveTextContent('Select PEM File');
  });

  it('typing during a read aborts it and keeps the typed text', async () => {
    renderTab();
    chooseField('private_key_pem');
    pick(fakeFile('a.pem'));
    const reader = lastReader();
    typeSecret(VALID_PEM);
    expect(reader.aborted).toBe(true);
    expect(fileLabel()).toHaveTextContent('Select PEM File');
    await act(async () => {
      reader.load(enc(pem('TEST KEY', 'TEFURQ==')));
    });
    expect(secret()).toHaveValue(VALID_PEM);
  });

  it('Clear during a read drops its late result', async () => {
    renderTab();
    chooseField('private_key_pem');
    typeSecret(VALID_PEM);
    pick(fakeFile('a.pem'));
    const reader = lastReader();
    fireEvent.click(within(form()).getByRole('button', { name: 'Clear PEM value' }));
    await act(async () => {
      reader.load(enc(pem('TEST KEY', 'TEFURQ==')));
    });
    expect(secret()).toHaveValue('');
  });

  it('Undo during a read restores the earlier text and drops the late result', async () => {
    renderTab();
    chooseField('private_key_pem');
    const prior = pem('TEST KEY', 'UFJJT1I=');
    typeSecret(prior);
    await loadFile('first.pem', enc(VALID_PEM));
    pick(fakeFile('second.pem'));
    const reader = lastReader();
    fireEvent.click(within(form()).getByRole('button', { name: 'Undo PEM file replacement' }));
    expect(secret()).toHaveValue(prior);
    expect(status()).toHaveTextContent('Restored previous PEM text.');
    await act(async () => {
      reader.load(enc(pem('TEST KEY', 'TEFURQ==')));
    });
    expect(secret()).toHaveValue(prior);
  });

  it('Clear removes the value, file badge, Undo and status', async () => {
    renderTab();
    chooseField('private_key_pem');
    typeSecret(pem('TEST KEY', 'UFJJT1I='));
    await loadFile('a.pem', enc(VALID_PEM));
    fireEvent.click(within(form()).getByRole('button', { name: 'Clear PEM value' }));
    expect(secret()).toHaveValue('');
    expect(within(form()).queryByText(/^a\.pem \(/)).not.toBeInTheDocument();
    expect(within(form()).queryByRole('button', { name: 'Undo PEM file replacement' })).not.toBeInTheDocument();
    expect(status()).toBeEmptyDOMElement();
  });

  it('unmounting during a read aborts it', () => {
    const h = renderTab();
    chooseField('private_key_pem');
    pick(fakeFile('a.pem'));
    const reader = lastReader();
    h.unmount();
    expect(reader.aborted).toBe(true);
  });
});

describe('ConnectionsTab credential form: pasted PEM text', () => {
  it('warns about encrypted keys and missing markers, and clears the warning for blank or valid text', () => {
    renderTab();
    chooseField('private_key_pem');
    typeSecret(ENCRYPTED_PEM);
    expect(status()).toHaveTextContent(/^Encrypted PEM key detected\./);
    typeSecret('no markers here');
    expect(status()).toHaveTextContent(/^Pasted text does not contain matching/);
    typeSecret('');
    expect(status()).toBeEmptyDOMElement();
    typeSecret('no markers here');
    typeSecret(VALID_PEM);
    expect(status()).toBeEmptyDOMElement();
  });

  it('typing over a loaded file removes the file badge and Undo', async () => {
    renderTab();
    chooseField('private_key_pem');
    typeSecret(pem('TEST KEY', 'UFJJT1I='));
    await loadFile('a.pem', enc(VALID_PEM));
    typeSecret(`${VALID_PEM}\n`);
    expect(within(form()).queryByText(/^a\.pem \(/)).not.toBeInTheDocument();
    expect(within(form()).queryByRole('button', { name: 'Undo PEM file replacement' })).not.toBeInTheDocument();
  });
});

describe('ConnectionsTab credential form: parent boundaries', () => {
  it('re-masks a revealed secret on a data-mode change and on Load Demo', async () => {
    const h = renderTab();
    typeSecret('tok');
    fireEvent.click(within(form()).getByRole('button', { name: 'Show secret' }));
    h.setMode('demo');
    expect(secret()).toHaveAttribute('type', 'password');

    fireEvent.click(within(form()).getByRole('button', { name: 'Show secret' }));
    expect(secret()).toHaveAttribute('type', 'text');
    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: 'Load Isolated Demo Data' }));
    });
    expect(h.onLoadDemo).toHaveBeenCalledTimes(1);
    expect(secret()).toHaveAttribute('type', 'password');
  });
});
