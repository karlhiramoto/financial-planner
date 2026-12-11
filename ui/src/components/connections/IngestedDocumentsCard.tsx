/**
 * Recent Ingested Documents & Provenance card on the Connections tab: one row per ingested
 * statement (file, source, parser, status badge, ingest time) with an Open link to its source
 * when the host can open links. Renders nothing when no documents have been ingested.
 */
import { ExternalLink } from 'lucide-react';
import type { IngestedDocItem } from '../../types';

interface IngestedDocumentsCardProps {
  documents: IngestedDocItem[];
  canOpenLinks: boolean;
  onOpenExternal: (url: string) => void;
}

export function IngestedDocumentsCard({ documents, canOpenLinks, onOpenExternal }: IngestedDocumentsCardProps) {
  if (documents.length === 0) return null;
  return (
    <div className="fp-card">
      <h3 className="fp-card-title">Recent Ingested Documents & Provenance</h3>
      <div className="fp-table-wrap">
        <table className="fp-table">
          <thead>
            <tr>
              <th>File</th>
              <th>Source</th>
              <th>Parser</th>
              <th>Status</th>
              <th>Ingested</th>
              <th>Link</th>
            </tr>
          </thead>
          <tbody>
            {documents.map((doc) => (
              <tr key={doc.id}>
                <td>{doc.filename}</td>
                <td>{doc.source_type}</td>
                <td><code>{doc.parser_used || 'pending'}</code></td>
                <td>
                  <span className={`fp-badge ${doc.status === 'parsed' ? 'fp-badge--ok' : 'fp-badge--warn'}`}>
                    {doc.status}
                  </span>
                </td>
                <td className="fp-muted">{doc.ingested_at.slice(0, 16)}</td>
                <td>
                  {doc.source_url && canOpenLinks ? (
                    <button type="button" className="fp-btn" onClick={() => onOpenExternal(doc.source_url!)}>
                      <ExternalLink size={12} aria-hidden="true" /> Open
                    </button>
                  ) : (
                    '—'
                  )}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </div>
  );
}
