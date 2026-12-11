/**
 * Linked Google Drive Statement Folders card on the Connections tab: the link form (folder URL
 * or ID, label, parser hint), the linked-folder table with Unlink, and the header
 * Sync Drive Statements button. Drive sync-to-chat state stays in ConnectionsTab because the
 * per-row Drive Sync button shares it.
 */
import React, { useState } from 'react';
import { FolderPlus, RefreshCw, Trash2 } from 'lucide-react';
import { errMsg } from '../../lib/format';
import type { GDriveFolderItem, HostBridge } from '../../types';
import type { ConnectionsFeedback } from './types';

interface DriveFoldersCardProps {
  folders: GDriveFolderItem[];
  bridge: HostBridge;
  /** True while ConnectionsTab's shared Drive sync-to-chat request is in flight. */
  driveSyncPending: boolean;
  onSyncDriveStatements: () => void;
  setFeedback: (feedback: ConnectionsFeedback | null) => void;
  onRefresh: () => Promise<void>;
}

export function DriveFoldersCard({
  folders,
  bridge,
  driveSyncPending,
  onSyncDriveStatements,
  setFeedback,
  onRefresh,
}: DriveFoldersCardProps) {
  // Add Google Drive Folder form state
  const [folderInput, setFolderInput] = useState('');
  const [folderLabel, setFolderLabel] = useState('');
  const [parserHint, setParserHint] = useState('auto');

  const handleAddDriveFolder = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!folderInput.trim()) return;
    setFeedback(null);
    try {
      await bridge.callServerTool('app_add_gdrive_folder', {
        folder_url_or_id: folderInput.trim(),
        label: folderLabel.trim() || 'Financial Statements',
        parser_hint: parserHint,
        recursive: true,
      });
      setFolderInput('');
      setFolderLabel('');
      setFeedback({ kind: 'status', text: 'Google Drive statement folder linked privately in profile.yaml.' });
      await onRefresh();
    } catch (err) {
      setFeedback({ kind: 'error', text: `Could not link Drive folder: ${errMsg(err)}` });
    }
  };

  const handleRemoveDriveFolder = async (folderId: string) => {
    setFeedback(null);
    try {
      await bridge.callServerTool('app_remove_gdrive_folder', { folder_id: folderId });
      setFeedback({ kind: 'status', text: `Unlinked Google Drive folder '${folderId}'.` });
      await onRefresh();
    } catch (err) {
      setFeedback({ kind: 'error', text: `Could not unlink Drive folder: ${errMsg(err)}` });
    }
  };

  return (
    <div className="fp-card">
      <div className="fp-card-header">
        <h3 className="fp-card-title">Linked Google Drive Statement Folders (GLOBAL — No VPN)</h3>
        {bridge.canMessage && (
          <button
            type="button"
            className="fp-btn fp-btn--primary"
            aria-busy={driveSyncPending || undefined}
            aria-disabled={driveSyncPending || undefined}
            onClick={onSyncDriveStatements}
          >
            <RefreshCw size={13} aria-hidden="true" className={driveSyncPending ? 'fp-spin' : undefined} />{' '}
            {driveSyncPending ? 'Sending…' : 'Sync Drive Statements'}
          </button>
        )}
      </div>
      <form className="fp-form-row" onSubmit={handleAddDriveFolder}>
        <input
          type="text"
          aria-label="Google Drive folder URL or ID"
          required
          className="fp-input"
          style={{ flex: '1 1 220px' }}
          placeholder="Paste Google Drive folder URL or ID"
          value={folderInput}
          onChange={(e) => setFolderInput(e.target.value)}
        />
        <input
          type="text"
          aria-label="Folder Label"
          className="fp-input"
          style={{ flex: '1 1 140px' }}
          placeholder="Label (e.g. Rental Statements)"
          value={folderLabel}
          onChange={(e) => setFolderLabel(e.target.value)}
        />
        <select
          aria-label="Statement Parser Hint"
          className="fp-select"
          value={parserHint}
          onChange={(e) => setParserHint(e.target.value)}
        >
          <option value="auto">Parser: Auto-Detect</option>
          <option value="appfolio_pdf">AppFolio Owner PDF</option>
          <option value="propertyware_pdf">Propertyware Owner PDF</option>
          <option value="broker_csv_ofx">Broker CSV / OFX</option>
          <option value="bank_csv_ofx">Bank / Card CSV / OFX</option>
          <option value="mortgage_pdf">Mortgage Statement PDF / CSV</option>
          <option value="hoa_statement">HOA Statement / Ledger (PDF / CSV)</option>
          <option value="tax_doc_pdf">Tax Forms (1099 / 1098)</option>
        </select>
        <button type="submit" className="fp-btn">
          <FolderPlus size={13} aria-hidden="true" /> Link Folder
        </button>
      </form>
      {folders.length === 0 ? (
        <p className="fp-kpi-sub" style={{ margin: 0 }}>
          No Google Drive folders linked yet. Linked folder IDs stay privately in <code>profile.yaml</code> (never committed to git).
        </p>
      ) : (
        <div className="fp-table-wrap">
          <table className="fp-table">
            <thead>
              <tr>
                <th>Label</th>
                <th>Folder ID</th>
                <th>Parser</th>
                <th>Last Synced</th>
                <th>Actions</th>
              </tr>
            </thead>
            <tbody>
              {folders.map((f) => (
                <tr key={f.folder_id}>
                  <td><strong>{f.label}</strong></td>
                  <td><code>{f.folder_id}</code></td>
                  <td>{f.parser_hint}</td>
                  <td className="fp-muted">{f.last_synced_at ? f.last_synced_at.slice(0, 16) : 'Never'}</td>
                  <td>
                    <button type="button" className="fp-btn" onClick={() => handleRemoveDriveFolder(f.folder_id)}>
                      <Trash2 size={12} aria-hidden="true" /> Unlink
                    </button>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </div>
  );
}
