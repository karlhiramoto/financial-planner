import React, { useMemo, useState } from 'react';
import { Plus, Trash2 } from 'lucide-react';
import { BENCHMARK_OPTIONS, benchmarkShortLabel } from './analystConstants';

interface RowState {
  id: number;
  symbol: string;
  weightPct: string;
}

interface Props {
  availableBenchmarks: string[];
  activeBlend: Record<string, number> | null;
  busy: boolean;
  onApply: (blend: Record<string, number>) => Promise<void>;
  onClear: () => Promise<void>;
  onClose: () => void;
}

const PRESETS: ReadonlyArray<{ label: string; weights: Record<string, number> }> = [
  { label: '70/30 Global (VT/AGG)', weights: { VT: 0.7, AGG: 0.3 } },
  { label: '80/20 US (S&P/AGG)', weights: { '^GSPC': 0.8, AGG: 0.2 } },
  { label: '50/50 US/Europe', weights: { '^GSPC': 0.5, VGK: 0.5 } },
];

export const CustomBenchmarkBuilder: React.FC<Props> = ({
  availableBenchmarks,
  activeBlend,
  busy,
  onApply,
  onClear,
  onClose,
}) => {
  const selectableSymbols = useMemo(() => {
    const base = BENCHMARK_OPTIONS.map((b) => b.symbol).filter((s) => s !== '60/40');
    const merged = Array.from(new Set([...base, ...availableBenchmarks.filter((s) => s !== '60/40' && s !== 'CUSTOM')]));
    return merged.length > 0 ? merged : ['^GSPC', 'VT', 'VGK', 'AGG'];
  }, [availableBenchmarks]);

  const [nextId, setNextId] = useState(10);
  const [rows, setRows] = useState<RowState[]>(() => {
    if (activeBlend && Object.keys(activeBlend).length > 0) {
      const total = Object.values(activeBlend).reduce((acc, w) => acc + w, 0) || 1;
      return Object.entries(activeBlend).map(([sym, w], idx) => ({
        id: idx + 1,
        symbol: sym,
        weightPct: String(Math.round((w / total) * 1000) / 10),
      }));
    }
    return [
      { id: 1, symbol: 'VT', weightPct: '70' },
      { id: 2, symbol: 'AGG', weightPct: '30' },
    ];
  });
  const [validationError, setValidationError] = useState<string | null>(null);

  const parsedTotal = useMemo(
    () =>
      rows.reduce((sum, r) => {
        const n = Number(r.weightPct);
        return sum + (Number.isFinite(n) && n > 0 ? n : 0);
      }, 0),
    [rows],
  );

  const handleAddRow = () => {
    if (rows.length >= 5) return;
    const used = new Set(rows.map((r) => r.symbol));
    const nextSym = selectableSymbols.find((s) => !used.has(s)) || selectableSymbols[0];
    setRows((prev) => [...prev, { id: nextId, symbol: nextSym, weightPct: '10' }]);
    setNextId((v) => v + 1);
    setValidationError(null);
  };

  const handleRemoveRow = (id: number) => {
    if (rows.length <= 2) return;
    setRows((prev) => prev.filter((r) => r.id !== id));
    setValidationError(null);
  };

  const handlePreset = (weights: Record<string, number>) => {
    const entries = Object.entries(weights);
    setRows(
      entries.map(([sym, w], idx) => ({
        id: nextId + idx,
        symbol: sym,
        weightPct: String(Math.round(w * 1000) / 10),
      })),
    );
    setNextId((v) => v + entries.length + 1);
    setValidationError(null);
  };

  const handleApply = async (e: React.FormEvent) => {
    e.preventDefault();
    if (busy) return;
    setValidationError(null);
    const seen = new Set<string>();
    const rawWeights: Array<[string, number]> = [];
    for (const row of rows) {
      const sym = row.symbol.trim().toUpperCase();
      if (!sym) {
        setValidationError('Select a benchmark symbol for every component.');
        return;
      }
      if (seen.has(sym)) {
        setValidationError(`Duplicate component '${benchmarkShortLabel(sym)}'. Combine weights into one row.`);
        return;
      }
      seen.add(sym);
      const w = Number(row.weightPct.trim());
      if (!row.weightPct.trim() || !Number.isFinite(w) || w <= 0) {
        setValidationError(`Weight for ${benchmarkShortLabel(sym)} must be a positive number.`);
        return;
      }
      rawWeights.push([sym, w]);
    }
    const sum = rawWeights.reduce((acc, [, w]) => acc + w, 0);
    if (!Number.isFinite(sum) || sum <= 0) {
      setValidationError('Total blend weight must be a finite number greater than 0%.');
      return;
    }
    const normalized: Record<string, number> = {};
    for (const [sym, w] of rawWeights) {
      const share = Number((w / sum).toFixed(6));
      if (share <= 0) {
        setValidationError(
          `Weight for ${benchmarkShortLabel(sym)} is too small relative to the blend total (must be at least 0.0001%).`,
        );
        return;
      }
      normalized[sym] = share;
    }
    await onApply(normalized);
  };

  return (
    <form
      className="fp-analyst-blend-panel"
      data-analyst-blend-panel="true"
      noValidate
      onSubmit={handleApply}
      aria-label="Custom Benchmark Blend Builder"
    >
      <div className="fp-card-header" style={{ marginBottom: 6 }}>
        <strong style={{ fontSize: 12 }}>Custom Blended Benchmark</strong>
        <div className="fp-form-row" style={{ margin: 0, gap: 4 }}>
          {PRESETS.map((p) => (
            <button
              key={p.label}
              type="button"
              className="fp-btn fp-btn--xs"
              disabled={busy}
              onClick={() => handlePreset(p.weights)}
            >
              {p.label}
            </button>
          ))}
        </div>
      </div>

      <div className="fp-analyst-blend-rows">
        {rows.map((row, idx) => (
          <div key={row.id} className="fp-analyst-blend-row">
            <label className="fp-sr-only" htmlFor={`fp-blend-sym-${row.id}`}>
              Component {idx + 1} symbol
            </label>
            <select
              id={`fp-blend-sym-${row.id}`}
              className="fp-select fp-select--compact"
              value={row.symbol}
              disabled={busy}
              onChange={(e) => {
                const nextSym = e.target.value;
                setRows((prev) => prev.map((r) => (r.id === row.id ? { ...r, symbol: nextSym } : r)));
                setValidationError(null);
              }}
            >
              {selectableSymbols.map((sym) => (
                <option key={sym} value={sym}>
                  {benchmarkShortLabel(sym)} ({sym})
                </option>
              ))}
            </select>

            <label className="fp-sr-only" htmlFor={`fp-blend-wt-${row.id}`}>
              Component {idx + 1} weight percent
            </label>
            <input
              id={`fp-blend-wt-${row.id}`}
              type="number"
              min="0"
              step="any"
              className="fp-input fp-input--compact"
              style={{ width: 78, minWidth: 0 }}
              value={row.weightPct}
              disabled={busy}
              onChange={(e) => {
                const val = e.target.value;
                setRows((prev) => prev.map((r) => (r.id === row.id ? { ...r, weightPct: val } : r)));
                setValidationError(null);
              }}
            />
            <span className="fp-muted">%</span>

            {rows.length > 2 && (
              <button
                type="button"
                className="fp-btn fp-btn--xs"
                aria-label={`Remove ${benchmarkShortLabel(row.symbol)}`}
                disabled={busy}
                onClick={() => handleRemoveRow(row.id)}
              >
                <Trash2 size={12} aria-hidden="true" />
              </button>
            )}
          </div>
        ))}
      </div>

      {validationError && (
        <div role="alert" className="fp-alert fp-alert--danger" style={{ marginTop: 6 }}>
          {validationError}
        </div>
      )}

      <div className="fp-form-row" style={{ marginTop: 8, justifyContent: 'space-between' }}>
        <div className="fp-form-row" style={{ margin: 0 }}>
          {rows.length < 5 && (
            <button type="button" className="fp-btn fp-btn--xs" disabled={busy} onClick={handleAddRow}>
              <Plus size={12} aria-hidden="true" /> Add Component
            </button>
          )}
          <span className="fp-kpi-sub">
            Sum: {Number.isFinite(parsedTotal) ? `${parsedTotal.toFixed(1)}%` : 'overflow'}
            {Number.isFinite(parsedTotal) && Math.abs(parsedTotal - 100) > 0.1 ? ' (auto-normalized to 100%)' : ''}
          </span>
        </div>
        <div className="fp-form-row" style={{ margin: 0 }}>
          {activeBlend && (
            <button
              type="button"
              data-analyst-filter-action="true"
              className="fp-btn fp-btn--xs"
              disabled={busy}
              onClick={async () => {
                if (busy) return;
                await onClear();
              }}
            >
              Clear Blend
            </button>
          )}
          <button
            type="button"
            data-analyst-filter-action="true"
            className="fp-btn fp-btn--xs"
            disabled={busy}
            onClick={onClose}
          >
            Close
          </button>
          <button
            type="submit"
            className="fp-btn fp-btn--xs fp-btn--primary"
            disabled={busy}
          >
            Apply Blend
          </button>
        </div>
      </div>
    </form>
  );
};
