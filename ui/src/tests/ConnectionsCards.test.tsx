/**
 * Characterization tests for two self-contained Connections tab cards: Linked Google Drive
 * Statement Folders (link/unlink form, folder table, header Drive sync-to-chat button) and
 * Recent Ingested Documents & Provenance (document table and source links). ConnectionsTab is
 * rendered directly so each test controls the bridge and observes `onRefresh`.
 */
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import { ConnectionsTab } from '../components/ConnectionsTab';
import type { ConnectionsPayload, GDriveFolderItem, HostBridge, IngestedDocItem } from '../types';
import { deferred, makeBridge, makeConnections, makeInstitution } from './fixtures';

const FOLDERS: GDriveFolderItem[] = [
  {
    folder_id: 'DEMO_FOLDER_RENTALS',
    label: 'Rental Statements',
    recursive: true,
    parser_hint: 'appfolio_pdf',
    enabled: true,
    last_synced_at: '2026-11-30T08:15:42Z',
  },
  {
    folder_id: 'DEMO_FOLDER_TAX',
    label: 'Tax Forms',
    recursive: true,
    parser_hint: 'tax_doc_pdf',
    enabled: true,
    last_synced_at: null,
  },
];

const DOCUMENTS: IngestedDocItem[] = [
  {
    id: 1,
    source_type: 'gdrive',
    external_id: 'DEMO_FILE_OWNER_STATEMENT',
    source_url: 'https://drive.google.com/file/d/DEMO_FILE_OWNER_STATEMENT/view',
    filename: 'synthetic_owner_statement.pdf',
    parser_used: 'appfolio_pdf',
    status: 'parsed',
    ingested_at: '2026-12-01T09:30:12Z',
  },
  {
    id: 2,
    source_type: 'imports_dir',
    external_id: null,
    source_url: null,
    filename: 'synthetic_broker_export.csv',
    parser_used: null,
    status: 'needs_review',
    ingested_at: '2026-12-02T14:05:59Z',
  },
];

interface Harness {
  bridge: HostBridge;
  onRefresh: ReturnType<typeof vi.fn>;
}

function renderTab(connections: ConnectionsPayload, bridgeOverrides: Partial<HostBridge> = {}): Harness {
  const bridge = makeBridge(bridgeOverrides);
  const onRefresh = vi.fn(async () => {});
  render(
    <ConnectionsTab
      connections={connections}
      bridge={bridge}
      canSync
      syncPending={false}
      syncingCountry={null}
      onSyncCountry={vi.fn(async () => {})}
      onRefresh={onRefresh}
      onLoadDemo={vi.fn(async () => {})}
      onSwitchToLive={vi.fn(async () => {})}
    />,
  );
  return { bridge, onRefresh };
}

function driveCard(): HTMLElement {
  const heading = screen.getByRole('heading', { name: /Linked Google Drive Statement Folders/i });
  const card = heading.closest('.fp-card');
  if (!(card instanceof HTMLElement)) throw new Error('Drive card not found');
  return card;
}

function documentsCard(): HTMLElement {
  const heading = screen.getByRole('heading', { name: 'Recent Ingested Documents & Provenance' });
  const card = heading.closest('.fp-card');
  if (!(card instanceof HTMLElement)) throw new Error('Documents card not found');
  return card;
}

describe('Linked Google Drive Statement Folders card', () => {
  it('shows the private-storage empty state and no table when no folders are linked', () => {
    renderTab(makeConnections());
    const card = driveCard();
    expect(card).toHaveTextContent(
      'No Google Drive folders linked yet. Linked folder IDs stay privately in profile.yaml (never committed to git).',
    );
    expect(within(card).queryByRole('table')).not.toBeInTheDocument();
    const parserSelect = within(card).getByLabelText('Statement Parser Hint') as HTMLSelectElement;
    expect(parserSelect).toHaveValue('auto');
    expect(Array.from(parserSelect.options).map((o) => o.value)).toEqual([
      'auto',
      'appfolio_pdf',
      'propertyware_pdf',
      'broker_csv_ofx',
      'bank_csv_ofx',
      'mortgage_pdf',
      'hoa_statement',
      'tax_doc_pdf',
    ]);
  });

  it('lists linked folders with label, ID, parser, and a minute-precision last sync or Never', () => {
    renderTab(makeConnections({ gdrive_folders: FOLDERS }));
    const rows = within(within(driveCard()).getByRole('table')).getAllByRole('row');
    expect(rows.map((r) => Array.from(r.querySelectorAll('td, th')).map((c) => c.textContent?.trim()))).toEqual([
      ['Label', 'Folder ID', 'Parser', 'Last Synced', 'Actions'],
      ['Rental Statements', 'DEMO_FOLDER_RENTALS', 'appfolio_pdf', '2026-11-30T08:15', 'Unlink'],
      ['Tax Forms', 'DEMO_FOLDER_TAX', 'tax_doc_pdf', 'Never', 'Unlink'],
    ]);
  });

  it('links a folder with trimmed input, the default label, the chosen parser, and recursion, then clears the text inputs', async () => {
    const callServerTool = vi.fn(async () => ({}));
    const h = renderTab(makeConnections(), { callServerTool });
    const card = driveCard();
    fireEvent.change(within(card).getByLabelText('Google Drive folder URL or ID'), {
      target: { value: '  https://drive.google.com/drive/folders/DEMO_FOLDER_NEW  ' },
    });
    fireEvent.change(within(card).getByLabelText('Folder Label'), { target: { value: '   ' } });
    fireEvent.change(within(card).getByLabelText('Statement Parser Hint'), { target: { value: 'tax_doc_pdf' } });

    await act(async () => {
      fireEvent.click(within(card).getByRole('button', { name: /Link Folder/i }));
    });

    expect(callServerTool).toHaveBeenCalledWith('app_add_gdrive_folder', {
      folder_url_or_id: 'https://drive.google.com/drive/folders/DEMO_FOLDER_NEW',
      label: 'Financial Statements',
      parser_hint: 'tax_doc_pdf',
      recursive: true,
    });
    const statusBanner = await screen.findByText('Google Drive statement folder linked privately in profile.yaml.');
    expect(statusBanner).toHaveAttribute('role', 'status');
    expect(statusBanner).not.toHaveClass('fp-alert--warn');
    expect(h.onRefresh).toHaveBeenCalledTimes(1);
    expect(within(card).getByLabelText('Google Drive folder URL or ID')).toHaveValue('');
    expect(within(card).getByLabelText('Folder Label')).toHaveValue('');
    // The parser hint is not reset after a successful link.
    expect(within(card).getByLabelText('Statement Parser Hint')).toHaveValue('tax_doc_pdf');
  });

  it('sends a trimmed custom label', async () => {
    const callServerTool = vi.fn(async () => ({}));
    renderTab(makeConnections(), { callServerTool });
    const card = driveCard();
    fireEvent.change(within(card).getByLabelText('Google Drive folder URL or ID'), {
      target: { value: 'DEMO_FOLDER_LABELLED' },
    });
    fireEvent.change(within(card).getByLabelText('Folder Label'), { target: { value: '  Brokerage Exports  ' } });
    await act(async () => {
      fireEvent.click(within(card).getByRole('button', { name: /Link Folder/i }));
    });
    expect(callServerTool).toHaveBeenCalledWith(
      'app_add_gdrive_folder',
      expect.objectContaining({ folder_url_or_id: 'DEMO_FOLDER_LABELLED', label: 'Brokerage Exports', parser_hint: 'auto' }),
    );
  });

  it('ignores a whitespace-only folder input without calling the server', async () => {
    const callServerTool = vi.fn(async () => ({}));
    const h = renderTab(makeConnections(), { callServerTool });
    const card = driveCard();
    const input = within(card).getByLabelText('Google Drive folder URL or ID');
    fireEvent.change(input, { target: { value: '   ' } });
    await act(async () => {
      fireEvent.submit(input.closest('form') as HTMLFormElement);
    });
    expect(callServerTool).not.toHaveBeenCalled();
    expect(h.onRefresh).not.toHaveBeenCalled();
    expect(input).toHaveValue('   ');
  });

  it('keeps the inputs, skips the refresh when linking fails, and clears the prior error while a retry is pending', async () => {
    const retryDeferred = deferred<Record<string, unknown>>();
    const callServerTool = vi
      .fn()
      .mockRejectedValueOnce(new Error('Folder not shared with the service account'))
      .mockImplementationOnce(() => retryDeferred.promise);
    const h = renderTab(makeConnections(), { callServerTool });
    const card = driveCard();
    fireEvent.change(within(card).getByLabelText('Google Drive folder URL or ID'), {
      target: { value: 'DEMO_FOLDER_PRIVATE' },
    });
    fireEvent.change(within(card).getByLabelText('Folder Label'), { target: { value: 'Private' } });
    await act(async () => {
      fireEvent.click(within(card).getByRole('button', { name: /Link Folder/i }));
    });

    expect(await screen.findByRole('alert')).toHaveTextContent(
      'Could not link Drive folder: Folder not shared with the service account',
    );
    expect(h.onRefresh).not.toHaveBeenCalled();
    expect(within(card).getByLabelText('Google Drive folder URL or ID')).toHaveValue('DEMO_FOLDER_PRIVATE');
    expect(within(card).getByLabelText('Folder Label')).toHaveValue('Private');

    // Re-submitting clears the prior error immediately while the request is in flight.
    act(() => {
      fireEvent.click(within(card).getByRole('button', { name: /Link Folder/i }));
    });
    await waitFor(() => expect(callServerTool).toHaveBeenCalledTimes(2));
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();

    await act(async () => {
      retryDeferred.resolve({});
    });
    const statusBanner = await screen.findByText('Google Drive statement folder linked privately in profile.yaml.');
    expect(statusBanner).toHaveAttribute('role', 'status');
  });

  it('unlinks a folder by ID, reports it, and refreshes', async () => {
    const callServerTool = vi.fn(async () => ({}));
    const h = renderTab(makeConnections({ gdrive_folders: FOLDERS }), { callServerTool });
    const row = within(driveCard()).getByRole('row', { name: /Tax Forms/ });
    await act(async () => {
      fireEvent.click(within(row).getByRole('button', { name: /Unlink/i }));
    });
    expect(callServerTool).toHaveBeenCalledWith('app_remove_gdrive_folder', { folder_id: 'DEMO_FOLDER_TAX' });
    const statusBanner = await screen.findByText("Unlinked Google Drive folder 'DEMO_FOLDER_TAX'.");
    expect(statusBanner).toHaveAttribute('role', 'status');
    expect(statusBanner).not.toHaveClass('fp-alert--warn');
    expect(h.onRefresh).toHaveBeenCalledTimes(1);
  });

  it('reports an unlink failure without refreshing and clears the prior error while a retry is pending', async () => {
    const retryDeferred = deferred<Record<string, unknown>>();
    const callServerTool = vi
      .fn()
      .mockRejectedValueOnce(new Error('profile.yaml is read-only'))
      .mockImplementationOnce(() => retryDeferred.promise);
    const h = renderTab(makeConnections({ gdrive_folders: FOLDERS }), { callServerTool });
    const row = within(driveCard()).getByRole('row', { name: /Rental Statements/ });
    await act(async () => {
      fireEvent.click(within(row).getByRole('button', { name: /Unlink/i }));
    });
    expect(await screen.findByRole('alert')).toHaveTextContent('Could not unlink Drive folder: profile.yaml is read-only');
    expect(h.onRefresh).not.toHaveBeenCalled();

    act(() => {
      fireEvent.click(within(row).getByRole('button', { name: /Unlink/i }));
    });
    await waitFor(() => expect(callServerTool).toHaveBeenCalledTimes(2));
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();

    await act(async () => {
      retryDeferred.resolve({});
    });
    const statusBanner = await screen.findByText("Unlinked Google Drive folder 'DEMO_FOLDER_RENTALS'.");
    expect(statusBanner).toHaveAttribute('role', 'status');
  });

  it('shows the header Drive sync button only when the host can message chat', () => {
    renderTab(makeConnections(), { canMessage: false });
    expect(within(driveCard()).queryByRole('button', { name: /Sync Drive Statements/i })).not.toBeInTheDocument();
  });

  it('shares Drive sync busy state and re-entrancy lock across the header button and gdrive_folder row, then confirms', async () => {
    const pending = deferred<void>();
    const sendMessage = vi.fn(() => pending.promise);
    const gdriveRowInst = makeInstitution({
      id: 'gdrive_sync',
      name: 'Google Drive Statements',
      connector_type: 'gdrive_folder',
      country_group: 'GLOBAL',
    });
    renderTab(makeConnections({ institutions: [gdriveRowInst] }), { sendMessage });
    const btn = within(driveCard()).getByRole('button', { name: /Sync Drive Statements/i });
    const instRow = screen.getByRole('row', { name: /Google Drive Statements/i });
    expect(btn).not.toHaveAttribute('aria-busy');

    await act(async () => {
      fireEvent.click(btn);
    });
    expect(sendMessage).toHaveBeenCalledTimes(1);
    const busyHeader = within(driveCard()).getByRole('button', { name: /Sending/ });
    expect(busyHeader).toHaveAttribute('aria-busy', 'true');
    expect(busyHeader).toHaveAttribute('aria-disabled', 'true');
    const busyRow = within(instRow).getByRole('button', { name: 'Sync Google Drive Statements' });
    expect(busyRow).toHaveTextContent(/Sending/);
    expect(busyRow).toHaveAttribute('aria-busy', 'true');
    expect(busyRow).toHaveAttribute('aria-disabled', 'true');

    // Clicking either control while the shared chat handoff is in flight is a no-op.
    fireEvent.click(busyHeader);
    fireEvent.click(busyRow);
    expect(sendMessage).toHaveBeenCalledTimes(1);

    await act(async () => {
      pending.resolve();
    });
    const statusBanner = await screen.findByText('Requested Google Drive statement sync in chat.');
    expect(statusBanner).toHaveAttribute('role', 'status');
    expect(statusBanner).not.toHaveClass('fp-alert--warn');
    expect(within(driveCard()).getByRole('button', { name: /Sync Drive Statements/i })).not.toHaveAttribute('aria-busy');
    expect(within(instRow).getByRole('button', { name: /Sync/i })).not.toHaveAttribute('aria-busy');
  });
});

describe('Recent Ingested Documents & Provenance card', () => {
  it('is omitted when no documents have been ingested', () => {
    renderTab(makeConnections());
    expect(screen.queryByRole('heading', { name: 'Recent Ingested Documents & Provenance' })).not.toBeInTheDocument();
  });

  it('lists documents with parser fallback, status badge tone, minute-precision time, and Open links', () => {
    renderTab(makeConnections({ recent_documents: DOCUMENTS }));
    const table = within(documentsCard()).getByRole('table');
    const rows = within(table).getAllByRole('row');
    expect(rows.map((r) => Array.from(r.querySelectorAll('td, th')).map((c) => c.textContent?.trim()))).toEqual([
      ['File', 'Source', 'Parser', 'Status', 'Ingested', 'Link'],
      ['synthetic_owner_statement.pdf', 'gdrive', 'appfolio_pdf', 'parsed', '2026-12-01T09:30', 'Open'],
      ['synthetic_broker_export.csv', 'imports_dir', 'pending', 'needs_review', '2026-12-02T14:05', '—'],
    ]);
    expect(within(rows[1]).getByText('parsed')).toHaveClass('fp-badge', 'fp-badge--ok');
    expect(within(rows[2]).getByText('needs_review')).toHaveClass('fp-badge', 'fp-badge--warn');
    expect(within(rows[1]).getByText('appfolio_pdf').tagName).toBe('CODE');
  });

  it('hides Open links when the host cannot open links', () => {
    renderTab(makeConnections({ recent_documents: DOCUMENTS }), { canOpenLinks: false });
    const card = documentsCard();
    expect(within(card).queryByRole('button', { name: /Open/ })).not.toBeInTheDocument();
    const rows = within(within(card).getByRole('table')).getAllByRole('row');
    expect(rows[1].querySelectorAll('td')[5]).toHaveTextContent('—');
  });

  it('opens the source document and reports an open failure', async () => {
    const openLink = vi
      .fn<(url: string) => Promise<void>>()
      .mockResolvedValueOnce(undefined)
      .mockRejectedValueOnce(new Error('Blocked by host'));
    renderTab(makeConnections({ recent_documents: DOCUMENTS }), { openLink });
    const open = within(documentsCard()).getByRole('button', { name: /Open/ });

    await act(async () => {
      fireEvent.click(open);
    });
    expect(openLink).toHaveBeenLastCalledWith('https://drive.google.com/file/d/DEMO_FILE_OWNER_STATEMENT/view');
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();

    await act(async () => {
      fireEvent.click(open);
    });
    await waitFor(() => {
      expect(screen.getByRole('alert')).toHaveTextContent('Could not open link: Blocked by host');
    });
    expect(openLink).toHaveBeenCalledTimes(2);
  });
});
