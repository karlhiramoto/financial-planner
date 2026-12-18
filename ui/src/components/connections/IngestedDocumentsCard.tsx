/**
 * Recent Ingested Documents & Provenance card on the Connections tab:
 * supports status filtering (`needs_review`, `all`, `parsed`, `ignored`),
 * filename search, pagination with automatic empty-tail clamping, inline
 * redacted preview inspection with focus management, chat handoff for
 * `record_parsed_statement`, and single/bulk Dismiss or Restore.
 * Renders nothing when no documents have been ingested.
 */
import { useEffect, useMemo, useRef, useState } from 'react';
import { ExternalLink, Eye, MessageSquare, RotateCcw, X } from 'lucide-react';
import {
  isSafeHttpUrl,
  type DocumentStatusCounts,
  type HostBridge,
  type IngestedDocItem,
  type IngestedDocPreview,
} from '../../types';
import { extractStructured } from '../../lib/dashboardContract';
import { errMsg } from '../../lib/format';

export type DocStatusFilter = 'needs_review' | 'all' | 'parsed' | 'ignored';

const PAGE_SIZE = 100;

interface IngestedDocumentsCardProps {
  documents: IngestedDocItem[];
  statusCounts?: DocumentStatusCounts;
  bridge: HostBridge;
  canCallServerTools: boolean;
  dataModeResetSeq?: number;
  modeSwitching?: boolean;
  canOpenLinks: boolean;
  onOpenExternal: (url: string) => void;
  onRefresh: () => Promise<void>;
}

function deriveCounts(
  documents: IngestedDocItem[],
  statusCounts?: DocumentStatusCounts,
): DocumentStatusCounts {
  if (statusCounts) return statusCounts;
  let parsed = 0;
  let needs_review = 0;
  let ignored = 0;
  for (const d of documents) {
    if (d.status === 'parsed') parsed += 1;
    else if (d.status === 'needs_review') needs_review += 1;
    else if (d.status === 'ignored') ignored += 1;
  }
  return { parsed, needs_review, ignored, total: documents.length };
}

function badgeClassForStatus(status: string): string {
  if (status === 'parsed') return 'fp-badge fp-badge--ok';
  if (status === 'needs_review') return 'fp-badge fp-badge--warn';
  return 'fp-badge';
}

export function IngestedDocumentsCard({
  documents,
  statusCounts,
  bridge,
  canCallServerTools,
  dataModeResetSeq = 0,
  modeSwitching = false,
  canOpenLinks,
  onOpenExternal,
  onRefresh,
}: IngestedDocumentsCardProps) {
  const initialCounts = deriveCounts(documents, statusCounts);
  const defaultFilter: DocStatusFilter =
    statusCounts && statusCounts.needs_review > 0 ? 'needs_review' : 'all';

  const [statusFilter, setStatusFilter] = useState<DocStatusFilter>(defaultFilter);
  const [searchQuery, setSearchQuery] = useState('');
  const [offset, setOffset] = useState(0);
  const [loadedDocs, setLoadedDocs] = useState<IngestedDocItem[] | null>(null);
  const [loadedTotal, setLoadedTotal] = useState<number | null>(null);
  const [liveCounts, setLiveCounts] = useState<DocumentStatusCounts | null>(null);
  const [loadingList, setLoadingList] = useState(false);

  const [selectedIds, setSelectedIds] = useState<Set<number>>(() => new Set());
  const [mutating, setMutating] = useState(false);
  const mutatingRef = useRef(false);
  const mutateSeqRef = useRef(0);

  const [previewDoc, setPreviewDoc] = useState<IngestedDocPreview | null>(null);
  const [previewLoadingId, setPreviewLoadingId] = useState<number | null>(null);
  const previewHeadingRef = useRef<HTMLHeadingElement | null>(null);
  const previewTriggerRef = useRef<HTMLButtonElement | null>(null);

  const [chatPendingId, setChatPendingId] = useState<number | null>(null);
  const chatPendingRef = useRef(false);
  const chatSeqRef = useRef(0);

  const [cardNotice, setCardNotice] = useState<{ kind: 'ok' | 'err'; text: string } | null>(null);

  const mountedRef = useRef(true);
  const loadSeqRef = useRef(0);
  const previewSeqRef = useRef(0);
  const resetSeqRef = useRef(dataModeResetSeq);
  resetSeqRef.current = dataModeResetSeq;
  const statusFilterRef = useRef<DocStatusFilter>(statusFilter);
  statusFilterRef.current = statusFilter;
  const offsetRef = useRef<number>(offset);
  offsetRef.current = offset;
  const loadedDocsRef = useRef<IngestedDocItem[] | null>(loadedDocs);
  loadedDocsRef.current = loadedDocs;
  const prevDocumentsRef = useRef<IngestedDocItem[]>(documents);
  const prevStatusCountsRef = useRef<DocumentStatusCounts | undefined>(statusCounts);
  const prevResetSeqRef = useRef<number>(dataModeResetSeq);
  const pendingResetRef = useRef(false);
  const resetSnapshotRef = useRef<{
    docs: IngestedDocItem[];
    counts: DocumentStatusCounts | undefined;
  }>({ docs: documents, counts: statusCounts });

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  const fetchDocumentPage = async (
    targetFilter: DocStatusFilter,
    targetOffset: number,
    allowClamp = true,
  ) => {
    if (!canCallServerTools) return;
    const seq = ++loadSeqRef.current;
    const startResetSeq = resetSeqRef.current;
    setLoadingList(true);
    try {
      const raw = await bridge.callServerTool('app_list_ingested_documents', {
        status: targetFilter,
        limit: PAGE_SIZE,
        offset: targetOffset,
      });
      if (!mountedRef.current || seq !== loadSeqRef.current || startResetSeq !== resetSeqRef.current) {
        return;
      }
      const data = extractStructured(raw);
      const docs = Array.isArray(data.documents) ? (data.documents as IngestedDocItem[]) : [];
      const counts = data.status_counts as DocumentStatusCounts | undefined;
      const total = typeof data.total === 'number' ? data.total : docs.length;
      if (docs.length === 0 && targetOffset > 0 && total > 0 && allowClamp) {
        const clampedOffset = Math.floor((total - 1) / PAGE_SIZE) * PAGE_SIZE;
        setOffset(clampedOffset);
        await fetchDocumentPage(targetFilter, clampedOffset, false);
        return;
      }
      setLoadedDocs(docs);
      setLoadedTotal(total);
      if (counts && typeof counts.total === 'number') {
        setLiveCounts(counts);
      }
    } catch (err) {
      if (!mountedRef.current || seq !== loadSeqRef.current || startResetSeq !== resetSeqRef.current) {
        return;
      }
      setCardNotice({ kind: 'err', text: `Could not load documents: ${errMsg(err)}` });
    } finally {
      if (mountedRef.current && seq === loadSeqRef.current) {
        setLoadingList(false);
      }
    }
  };

  const applyDefaultFilterForPayload = (
    nextDocs: IngestedDocItem[],
    nextCounts: DocumentStatusCounts | undefined,
  ) => {
    const nextFilter: DocStatusFilter =
      nextCounts && nextCounts.needs_review > 0 ? 'needs_review' : 'all';
    setStatusFilter(nextFilter);
    statusFilterRef.current = nextFilter;
    setOffset(0);
    offsetRef.current = 0;
    const needsServerPage =
      nextFilter === 'needs_review' ||
      Boolean(nextCounts && nextCounts.total > nextDocs.length);
    if (canCallServerTools && needsServerPage) {
      void fetchDocumentPage(nextFilter, 0);
    }
  };

  // Single combined reset + initial/post-mode-switch auto-load effect.
  // When `dataModeResetSeq` bumps BEFORE the new mode's `connections` payload arrives
  // (as in `App.switchDataMode`), defer picking the default filter until the next
  // `documents`/`statusCounts` update so we never pick from the previous mode's counts.
  useEffect(() => {
    loadSeqRef.current += 1;
    previewSeqRef.current += 1;
    chatSeqRef.current += 1;
    mutateSeqRef.current += 1;
    mutatingRef.current = false;
    chatPendingRef.current = false;
    previewTriggerRef.current = null;

    setLoadingList(false);
    setMutating(false);
    setLoadedDocs(null);
    setLoadedTotal(null);
    setOffset(0);
    setSearchQuery('');
    setSelectedIds(new Set());
    setPreviewDoc(null);
    setPreviewLoadingId(null);
    setChatPendingId(null);
    setCardNotice(null);

    if (dataModeResetSeq === prevResetSeqRef.current) {
      pendingResetRef.current = false;
      setLiveCounts(statusCounts ?? null);
      prevDocumentsRef.current = documents;
      prevStatusCountsRef.current = statusCounts;
      applyDefaultFilterForPayload(documents, statusCounts);
      return;
    }
    prevResetSeqRef.current = dataModeResetSeq;

    const payloadAlreadyUpdated =
      documents !== prevDocumentsRef.current || statusCounts !== prevStatusCountsRef.current;
    prevDocumentsRef.current = documents;
    prevStatusCountsRef.current = statusCounts;
    if (payloadAlreadyUpdated) {
      pendingResetRef.current = false;
      setLiveCounts(statusCounts ?? null);
      applyDefaultFilterForPayload(documents, statusCounts);
    } else {
      pendingResetRef.current = true;
      resetSnapshotRef.current = { docs: documents, counts: statusCounts };
      setLiveCounts(null);
    }
  }, [dataModeResetSeq]); // eslint-disable-line react-hooks/exhaustive-deps

  // Sync counts, finalize deferred mode-switch resets, and refresh any loaded page on parent updates.
  useEffect(() => {
    const docsChanged = prevDocumentsRef.current !== documents;
    const countsChanged = prevStatusCountsRef.current !== statusCounts;
    prevDocumentsRef.current = documents;
    prevStatusCountsRef.current = statusCounts;

    if (pendingResetRef.current) {
      const arrivedNewPayload =
        documents !== resetSnapshotRef.current.docs ||
        statusCounts !== resetSnapshotRef.current.counts;
      if (arrivedNewPayload) {
        pendingResetRef.current = false;
        setLiveCounts(statusCounts ?? null);
        applyDefaultFilterForPayload(documents, statusCounts);
      }
      return;
    }

    if (statusCounts) {
      setLiveCounts(statusCounts);
    }
    const grewBeyondRecent =
      statusFilterRef.current === 'all' &&
      Boolean(statusCounts && statusCounts.total > documents.length);
    if (
      (docsChanged || countsChanged) &&
      (loadedDocsRef.current !== null || grewBeyondRecent) &&
      canCallServerTools &&
      !mutatingRef.current
    ) {
      void fetchDocumentPage(statusFilterRef.current, offsetRef.current);
    }
  }, [documents, statusCounts]); // eslint-disable-line react-hooks/exhaustive-deps

  // Focus preview heading whenever a document preview opens.
  useEffect(() => {
    if (previewDoc) {
      previewHeadingRef.current?.focus();
    }
  }, [previewDoc?.id]); // eslint-disable-line react-hooks/exhaustive-deps

  const effectiveCounts = liveCounts ?? initialCounts;

  const baseDocs = useMemo(() => {
    if (loadedDocs !== null) return loadedDocs;
    if (statusFilter === 'all') return documents;
    return documents.filter((d) => d.status === statusFilter);
  }, [loadedDocs, documents, statusFilter]);

  const visibleDocs = useMemo(() => {
    const q = searchQuery.trim().toLowerCase();
    if (!q) return baseDocs;
    return baseDocs.filter(
      (d) =>
        d.filename.toLowerCase().includes(q) ||
        d.source_type.toLowerCase().includes(q) ||
        (d.parser_used || 'pending').toLowerCase().includes(q),
    );
  }, [baseDocs, searchQuery]);

  if (documents.length === 0 && effectiveCounts.total === 0) return null;

  const canManage = canCallServerTools && !modeSwitching;
  const selectableVisibleDocs = visibleDocs.filter(
    (d) => d.status === 'needs_review' || d.status === 'ignored',
  );
  const selectedNeedsReviewIds = visibleDocs
    .filter((d) => d.status === 'needs_review' && selectedIds.has(d.id))
    .map((d) => d.id);
  const selectedIgnoredIds = visibleDocs
    .filter((d) => d.status === 'ignored' && selectedIds.has(d.id))
    .map((d) => d.id);
  const allSelectableChecked =
    selectableVisibleDocs.length > 0 &&
    selectableVisibleDocs.every((d) => selectedIds.has(d.id));

  const handleSelectFilter = (next: DocStatusFilter) => {
    if (loadingList || mutating || modeSwitching) return;
    setStatusFilter(next);
    setOffset(0);
    setSelectedIds(new Set());
    setCardNotice(null);
    if (canCallServerTools) {
      void fetchDocumentPage(next, 0);
    } else {
      setLoadedDocs(null);
      setLoadedTotal(null);
    }
  };

  const handleToggleAll = () => {
    if (allSelectableChecked) {
      setSelectedIds(new Set());
    } else {
      setSelectedIds(new Set(selectableVisibleDocs.map((d) => d.id)));
    }
  };

  const handleToggleRow = (docId: number) => {
    setSelectedIds((prev) => {
      const next = new Set(prev);
      if (next.has(docId)) next.delete(docId);
      else next.add(docId);
      return next;
    });
  };

  const handleClosePreview = () => {
    setPreviewDoc(null);
    const trigger = previewTriggerRef.current;
    previewTriggerRef.current = null;
    if (trigger && trigger.isConnected) {
      trigger.focus();
    }
  };

  const handleStatusAction = async (docIds: number[], action: 'ignore' | 'restore') => {
    if (!canManage || docIds.length === 0 || mutatingRef.current) return;
    const seq = ++mutateSeqRef.current;
    mutatingRef.current = true;
    setMutating(true);
    setCardNotice(null);
    const startResetSeq = resetSeqRef.current;
    try {
      const raw = await bridge.callServerTool('app_update_ingested_documents_status', {
        document_ids: docIds,
        action,
      });
      if (!mountedRef.current || startResetSeq !== resetSeqRef.current || seq !== mutateSeqRef.current) {
        return;
      }
      const data = extractStructured(raw);
      const updated = typeof data.updated_count === 'number' ? data.updated_count : docIds.length;
      const counts = data.status_counts as DocumentStatusCounts | undefined;
      if (counts && typeof counts.total === 'number') {
        setLiveCounts(counts);
      }
      setSelectedIds((prev) => {
        const next = new Set(prev);
        for (const id of docIds) next.delete(id);
        return next;
      });
      if (updated > 0) {
        setPreviewDoc((prev) =>
          prev && docIds.includes(prev.id)
            ? { ...prev, status: action === 'ignore' ? 'ignored' : 'needs_review' }
            : prev,
        );
      }
      const verb = action === 'ignore' ? 'Dismissed' : 'Restored';
      setCardNotice({
        kind: 'ok',
        text: `${verb} ${updated} statement document${updated === 1 ? '' : 's'}.`,
      });
      await fetchDocumentPage(statusFilterRef.current, offsetRef.current);
      if (!mountedRef.current || startResetSeq !== resetSeqRef.current || seq !== mutateSeqRef.current) {
        return;
      }
      await onRefresh();
    } catch (err) {
      if (!mountedRef.current || startResetSeq !== resetSeqRef.current || seq !== mutateSeqRef.current) {
        return;
      }
      setCardNotice({
        kind: 'err',
        text: `Could not update document status: ${errMsg(err)}`,
      });
    } finally {
      if (seq === mutateSeqRef.current && startResetSeq === resetSeqRef.current) {
        mutatingRef.current = false;
        if (mountedRef.current) {
          setMutating(false);
        }
      }
    }
  };

  const handleInspect = async (doc: IngestedDocItem, triggerEl?: HTMLButtonElement | null) => {
    if (previewDoc?.id === doc.id) {
      handleClosePreview();
      return;
    }
    if (!canManage) return;
    if (triggerEl) {
      previewTriggerRef.current = triggerEl;
    }
    const seq = ++previewSeqRef.current;
    const startResetSeq = resetSeqRef.current;
    setPreviewLoadingId(doc.id);
    setCardNotice(null);
    try {
      const raw = await bridge.callServerTool('app_get_ingested_document_preview', {
        document_id: doc.id,
      });
      if (!mountedRef.current || seq !== previewSeqRef.current || startResetSeq !== resetSeqRef.current) {
        return;
      }
      const data = extractStructured(raw);
      setPreviewDoc(data as unknown as IngestedDocPreview);
    } catch (err) {
      if (!mountedRef.current || seq !== previewSeqRef.current || startResetSeq !== resetSeqRef.current) {
        return;
      }
      setCardNotice({ kind: 'err', text: `Could not load preview: ${errMsg(err)}` });
    } finally {
      if (mountedRef.current && seq === previewSeqRef.current) {
        setPreviewLoadingId(null);
      }
    }
  };

  const handleReviewInChat = async (doc: IngestedDocItem) => {
    if (!bridge.canMessage || modeSwitching || chatPendingRef.current) return;
    const seq = ++chatSeqRef.current;
    chatPendingRef.current = true;
    setChatPendingId(doc.id);
    setCardNotice(null);
    const startResetSeq = resetSeqRef.current;
    try {
      // Send only the integer document ID (never untrusted filenames from shared Drive / downloads)
      // so external filenames cannot inject instructions into a user-role chat message.
      await bridge.sendMessage(
        `Review ingested statement document #${doc.id} using list_ingested_documents(status="all", document_ids=[${doc.id}], include_preview=True) and record_parsed_statement (or update_ingested_documents_status if it should be dismissed).`,
      );
      if (mountedRef.current && seq === chatSeqRef.current && startResetSeq === resetSeqRef.current) {
        setCardNotice({
          kind: 'ok',
          text: `Sent document #${doc.id} to chat for review.`,
        });
      }
    } catch (err) {
      if (mountedRef.current && seq === chatSeqRef.current && startResetSeq === resetSeqRef.current) {
        setCardNotice({ kind: 'err', text: `Could not send review request to chat: ${errMsg(err)}` });
      }
    } finally {
      if (seq === chatSeqRef.current && startResetSeq === resetSeqRef.current) {
        chatPendingRef.current = false;
        if (mountedRef.current) {
          setChatPendingId(null);
        }
      }
    }
  };

  const totalForCurrentFilter =
    loadedTotal !== null
      ? loadedTotal
      : statusFilter === 'all'
        ? effectiveCounts.total
        : effectiveCounts[statusFilter];
  const hasPrevPage = offset > 0;
  const hasNextPage = loadedDocs !== null && offset + loadedDocs.length < totalForCurrentFilter;
  const loadedCount = loadedDocs?.length ?? visibleDocs.length;

  return (
    <div className="fp-card">
      <div className="fp-card-header">
        <h3 className="fp-card-title">Recent Ingested Documents & Provenance</h3>
        {effectiveCounts.needs_review > 0 && (
          <span className="fp-badge fp-badge--warn">
            {effectiveCounts.needs_review} needs review
          </span>
        )}
      </div>

      <div className="fp-form-row" role="group" aria-label="Filter ingested documents by status">
        {(
          [
            ['needs_review', `Needs Review (${effectiveCounts.needs_review})`],
            ['all', `All (${effectiveCounts.total})`],
            ['parsed', `Parsed (${effectiveCounts.parsed})`],
            ['ignored', `Ignored (${effectiveCounts.ignored})`],
          ] as const
        ).map(([key, label]) => (
          <button
            key={key}
            type="button"
            className={`fp-btn ${statusFilter === key ? 'fp-btn--primary' : ''}`}
            aria-pressed={statusFilter === key}
            disabled={loadingList || mutating || modeSwitching}
            onClick={() => handleSelectFilter(key)}
          >
            {label}
          </button>
        ))}

        <input
          type="search"
          className="fp-input"
          aria-label="Filter documents by filename"
          placeholder="Filter loaded page by filename, source, or parser..."
          value={searchQuery}
          onChange={(e) => setSearchQuery(e.target.value)}
        />
      </div>

      {canManage && (selectedNeedsReviewIds.length > 0 || selectedIgnoredIds.length > 0) && (
        <div className="fp-form-row">
          {selectedNeedsReviewIds.length > 0 && (
            <button
              type="button"
              className="fp-btn"
              disabled={mutating}
              onClick={() => void handleStatusAction(selectedNeedsReviewIds, 'ignore')}
            >
              Dismiss Selected ({selectedNeedsReviewIds.length})
            </button>
          )}
          {selectedIgnoredIds.length > 0 && (
            <button
              type="button"
              className="fp-btn"
              disabled={mutating}
              onClick={() => void handleStatusAction(selectedIgnoredIds, 'restore')}
            >
              <RotateCcw size={12} aria-hidden="true" /> Restore Selected ({selectedIgnoredIds.length})
            </button>
          )}
        </div>
      )}

      {cardNotice && (
        <div
          className={`fp-alert ${cardNotice.kind === 'err' ? 'fp-alert--danger' : ''}`}
          role={cardNotice.kind === 'err' ? 'alert' : 'status'}
          aria-live={cardNotice.kind === 'err' ? undefined : 'polite'}
        >
          {cardNotice.text}
        </div>
      )}

      {previewDoc && (
        <div className="fp-doc-preview" role="region" aria-label={`Preview for ${previewDoc.filename}`}>
          <div className="fp-card-header">
            <h4 ref={previewHeadingRef} tabIndex={-1} className="fp-card-title">
              #{previewDoc.id} — {previewDoc.filename}{' '}
              <span className={badgeClassForStatus(previewDoc.status)}>{previewDoc.status}</span>
            </h4>
            <div className="fp-form-row">
              {bridge.canMessage && previewDoc.status === 'needs_review' && (
                <button
                  type="button"
                  className="fp-btn fp-btn--primary"
                  aria-busy={chatPendingId === previewDoc.id ? 'true' : undefined}
                  aria-disabled={chatPendingId !== null || modeSwitching ? 'true' : undefined}
                  disabled={chatPendingId !== null || modeSwitching}
                  onClick={() => void handleReviewInChat(previewDoc)}
                >
                  <MessageSquare size={12} aria-hidden="true" /> Review in Chat
                </button>
              )}
              {canManage && previewDoc.status === 'needs_review' && (
                <button
                  type="button"
                  className="fp-btn"
                  disabled={mutating}
                  onClick={() => void handleStatusAction([previewDoc.id], 'ignore')}
                >
                  Dismiss
                </button>
              )}
              {canManage && previewDoc.status === 'ignored' && (
                <button
                  type="button"
                  className="fp-btn"
                  disabled={mutating}
                  onClick={() => void handleStatusAction([previewDoc.id], 'restore')}
                >
                  <RotateCcw size={12} aria-hidden="true" /> Restore
                </button>
              )}
              <button
                type="button"
                className="fp-btn"
                aria-label="Close document preview"
                onClick={handleClosePreview}
              >
                <X size={12} aria-hidden="true" /> Close
              </button>
            </div>
          </div>
          {previewDoc.extracted_summary && Object.keys(previewDoc.extracted_summary).length > 0 && (
            <pre className="fp-doc-preview-pre">
              {JSON.stringify(previewDoc.extracted_summary, null, 2)}
            </pre>
          )}
          {previewDoc.raw_preview_text ? (
            <pre className="fp-doc-preview-pre">
              {previewDoc.raw_preview_text}
              {previewDoc.preview_truncated ? '\n… (preview truncated)' : ''}
            </pre>
          ) : (
            <p className="fp-muted">
              No extracted text preview available (for example, a scanned image PDF).
            </p>
          )}
        </div>
      )}

      {visibleDocs.length === 0 ? (
        <p className="fp-muted">
          {loadingList
            ? 'Loading documents…'
            : searchQuery.trim()
              ? 'No documents match your filter.'
              : statusFilter === 'needs_review'
                ? 'No statement documents currently need review.'
                : statusFilter === 'ignored'
                  ? 'No ignored documents.'
                  : 'No documents in this view.'}
        </p>
      ) : (
        <div className="fp-table-wrap">
          <table className="fp-table">
            <thead>
              <tr>
                {canManage && (
                  <th scope="col">
                    <input
                      type="checkbox"
                      aria-label="Select all reviewable documents"
                      checked={allSelectableChecked}
                      disabled={selectableVisibleDocs.length === 0}
                      onChange={handleToggleAll}
                    />
                  </th>
                )}
                <th scope="col">File</th>
                <th scope="col">Source</th>
                <th scope="col">Parser</th>
                <th scope="col">Status</th>
                <th scope="col">Ingested</th>
                <th scope="col">Actions</th>
              </tr>
            </thead>
            <tbody>
              {visibleDocs.map((doc) => {
                const isSelectable = doc.status === 'needs_review' || doc.status === 'ignored';
                const hasSafeLink = Boolean(canOpenLinks && doc.source_url && isSafeHttpUrl(doc.source_url));
                return (
                  <tr key={doc.id}>
                    {canManage && (
                      <td>
                        {isSelectable ? (
                          <input
                            type="checkbox"
                            aria-label={`Select ${doc.filename}`}
                            checked={selectedIds.has(doc.id)}
                            onChange={() => handleToggleRow(doc.id)}
                          />
                        ) : null}
                      </td>
                    )}
                    <td>{doc.filename}</td>
                    <td>{doc.source_type}</td>
                    <td>
                      <code>{doc.parser_used || 'pending'}</code>
                    </td>
                    <td>
                      <span className={badgeClassForStatus(doc.status)}>{doc.status}</span>
                    </td>
                    <td className="fp-muted">{doc.ingested_at.slice(0, 16)}</td>
                    <td>
                      <div className="fp-form-row">
                        {canCallServerTools && (
                          <button
                            type="button"
                            className="fp-btn"
                            disabled={previewLoadingId === doc.id || modeSwitching}
                            aria-expanded={previewDoc?.id === doc.id}
                            aria-busy={previewLoadingId === doc.id ? 'true' : undefined}
                            aria-label={`Inspect ${doc.filename}`}
                            onClick={(e) => void handleInspect(doc, e.currentTarget)}
                          >
                            <Eye size={12} aria-hidden="true" />{' '}
                            {previewDoc?.id === doc.id ? 'Hide' : 'Inspect'}
                          </button>
                        )}
                        {canManage && doc.status === 'needs_review' && (
                          <button
                            type="button"
                            className="fp-btn"
                            disabled={mutating}
                            aria-label={`Dismiss ${doc.filename}`}
                            onClick={() => void handleStatusAction([doc.id], 'ignore')}
                          >
                            Dismiss
                          </button>
                        )}
                        {canManage && doc.status === 'ignored' && (
                          <button
                            type="button"
                            className="fp-btn"
                            disabled={mutating}
                            aria-label={`Restore ${doc.filename}`}
                            onClick={() => void handleStatusAction([doc.id], 'restore')}
                          >
                            <RotateCcw size={12} aria-hidden="true" /> Restore
                          </button>
                        )}
                        {hasSafeLink ? (
                          <button
                            type="button"
                            className="fp-btn"
                            aria-label={`Open ${doc.filename}`}
                            onClick={() => onOpenExternal(doc.source_url!)}
                          >
                            <ExternalLink size={12} aria-hidden="true" /> Open
                          </button>
                        ) : !canCallServerTools ? (
                          '—'
                        ) : null}
                      </div>
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      )}

      {(hasPrevPage || hasNextPage) && loadedCount > 0 && (
        <div className="fp-form-row">
          <button
            type="button"
            className="fp-btn"
            disabled={!hasPrevPage || loadingList || mutating || modeSwitching}
            onClick={() => {
              const nextOffset = Math.max(0, offset - PAGE_SIZE);
              setOffset(nextOffset);
              setSelectedIds(new Set());
              void fetchDocumentPage(statusFilter, nextOffset);
            }}
          >
            Previous
          </button>
          <span className="fp-muted">
            Showing {offset + 1}–{offset + loadedCount} of {totalForCurrentFilter}
            {searchQuery.trim() ? ` (${visibleDocs.length} matching)` : ''}
          </span>
          <button
            type="button"
            className="fp-btn"
            disabled={!hasNextPage || loadingList || mutating || modeSwitching}
            onClick={() => {
              const nextOffset = offset + PAGE_SIZE;
              setOffset(nextOffset);
              setSelectedIds(new Set());
              void fetchDocumentPage(statusFilter, nextOffset);
            }}
          >
            Next
          </button>
        </div>
      )}
    </div>
  );
}
