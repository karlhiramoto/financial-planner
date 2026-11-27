import React, { useMemo, useRef, useState } from 'react';
import {
  Bar,
  BarChart,
  CartesianGrid,
  Legend,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from 'recharts';
import {
  AlertTriangle,
  ArrowLeftRight,
  MessageSquare,
  Plus,
  Receipt,
  Repeat,
  Search,
} from 'lucide-react';
import { CurrencyCode, HostBridge, formatMoney, formatSignedCurrency } from '../types';

export interface SpendingCategorySlice {
  category: string;
  total_usd: number;
  total_eur: number;
  monthly_avg_usd: number;
  monthly_avg_eur?: number;
  share_pct: number;
  tx_count: number;
}

export interface SpendingCurrencySlice {
  currency: string;
  spend_local: number;
  spend_usd: number;
  share_pct: number;
}

export interface SpendingMonthlyPoint {
  month: string;
  spend_usd: number;
  income_usd: number;
  net_usd: number;
  spend_eur: number;
  income_eur: number;
}

export interface RecurringChargeItem {
  merchant: string;
  category: string;
  cadence: 'monthly' | 'annual' | string;
  avg_amount_usd: number;
  annualized_usd: number;
  occurrences: number;
  last_date: string;
}

export interface SpendingTransactionItem {
  id: number | string;
  account_id: string;
  account_name: string;
  booking_date: string;
  merchant: string;
  description: string;
  category: string;
  tx_type: string;
  amount_local: number;
  currency: string;
  amount_usd: number;
  amount_eur: number;
  is_internal_transfer: boolean;
  is_recurring: boolean;
}

export interface CategoryRuleItem {
  id: number | string;
  pattern: string;
  category: string;
  tx_type: string | null;
  priority: number;
}

export interface SpendingAnalysisReport {
  start_date: string | null;
  end_date: string | null;
  months_covered: number;
  display_currency: CurrencyCode;
  fx_usd_per_eur: number;
  fx_as_of: string;
  include_pending: boolean;
  summary: {
    total_spend_usd: number;
    total_spend_eur: number;
    total_income_usd: number;
    total_income_eur: number;
    net_savings_usd: number;
    net_savings_eur?: number;
    monthly_burn_usd: number;
    monthly_burn_eur: number;
    monthly_income_usd: number;
    monthly_income_eur?: number;
    savings_rate_pct: number | null;
    internal_transfers_excluded_count: number;
    internal_transfers_excluded_usd: number;
    recurring_monthly_usd: number;
  };
  by_category: SpendingCategorySlice[];
  by_currency: SpendingCurrencySlice[];
  monthly_trend: SpendingMonthlyPoint[];
  recurring_charges: RecurringChargeItem[];
  transactions: SpendingTransactionItem[];
  transactions_total_count: number;
  category_rules: CategoryRuleItem[];
  warnings: string[];
  advisory_disclaimer: string;
}

export interface SpendingTabFilters {
  window: '30D' | '90D' | '6M' | '12M' | 'ALL';
  include_pending: boolean;
}

export interface SpendingTabProps {
  spending: SpendingAnalysisReport | null;
  currency: CurrencyCode;
  filters: SpendingTabFilters;
  bridge: HostBridge;
  onChangeFilters: (next: SpendingTabFilters) => Promise<void>;
  onRefresh: () => Promise<void>;
}

const WINDOWS: Array<SpendingTabFilters['window']> = ['30D', '90D', '6M', '12M', 'ALL'];

const DEFAULT_DISCLAIMER =
  'Spending analytics are computed locally from synced read-only banking/card records and historical FX rates. Verify tax-deductible or business expenses with your accountant.';

function formatLocalAmount(amount: number, currencyCode: string, decimals = 2): string {
  const code = (currencyCode || 'USD').toUpperCase();
  if (code === 'USD' || code === 'EUR') {
    return formatSignedCurrency(amount, code, decimals);
  }
  const absFormatted = Math.abs(amount).toLocaleString('en-US', {
    minimumFractionDigits: decimals,
    maximumFractionDigits: decimals,
  });
  const sign = amount < 0 ? '-' : '';
  if (code === 'GBP') return `${sign}£${absFormatted}`;
  return `${sign}${absFormatted} ${code}`;
}

function escapeRegexLiteral(raw: string): string {
  return raw.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
}

function formatCadence(cadence: string): string {
  const lower = cadence.toLowerCase();
  if (lower === 'monthly') return 'Monthly';
  if (lower === 'annual' || lower === 'yearly') return 'Annual';
  return cadence;
}

export const SpendingTab: React.FC<SpendingTabProps> = ({
  spending,
  currency,
  filters,
  bridge,
  onChangeFilters,
  onRefresh,
}) => {
  const [busyFilters, setBusyFilters] = useState(false);
  const [busyChat, setBusyChat] = useState(false);
  const [actionError, setActionError] = useState<string | null>(null);

  const [searchQuery, setSearchQuery] = useState('');
  const [showInternalTransfers, setShowInternalTransfers] = useState(false);

  const [rulePattern, setRulePattern] = useState('');
  const [ruleCategory, setRuleCategory] = useState('');
  const [ruleTxType, setRuleTxType] = useState('');
  const [busyRule, setBusyRule] = useState(false);
  const [ruleFeedback, setRuleFeedback] = useState<{ kind: 'status' | 'error'; text: string } | null>(null);

  const ruleCategoryRef = useRef<HTMLInputElement | null>(null);

  const transactions = spending?.transactions ?? [];

  const internalCountInList = useMemo(
    () => transactions.filter((tx) => Boolean(tx.is_internal_transfer)).length,
    [transactions],
  );

  const filteredTransactions = useMemo(() => {
    const q = searchQuery.trim().toLowerCase();
    return transactions.filter((tx) => {
      if (!showInternalTransfers && Boolean(tx.is_internal_transfer)) {
        return false;
      }
      if (!q) return true;
      return (
        tx.merchant.toLowerCase().includes(q) ||
        tx.description.toLowerCase().includes(q) ||
        tx.category.toLowerCase().includes(q) ||
        tx.account_name.toLowerCase().includes(q)
      );
    });
  }, [transactions, searchQuery, showInternalTransfers]);

  if (!spending) {
    return (
      <div className="fp-card">
        <p className="fp-muted">Loading Banking & Multi-Currency Spending analysis...</p>
      </div>
    );
  }

  const fx = spending.fx_usd_per_eur || 1.1;
  // Format chart series strictly in spending.display_currency so currency symbols never desync during in-flight toggles
  const chartCcy: CurrencyCode = spending.display_currency || currency;
  const s = spending.summary;
  const errMsg = (err: unknown) => (err instanceof Error ? err.message : String(err));

  const monthsDivisor = spending.months_covered > 0 ? spending.months_covered : 1;
  const monthlyIncomeEur = s.monthly_income_eur ?? s.total_income_eur / monthsDivisor;
  const netSavingsEur = s.net_savings_eur ?? s.total_income_eur - s.total_spend_eur;

  const formatPrimaryBurn =
    currency === 'EUR'
      ? formatSignedCurrency(s.monthly_burn_eur, 'EUR', 0)
      : formatSignedCurrency(s.monthly_burn_usd, 'USD', 0);
  const formatSecondaryBurn =
    currency === 'EUR'
      ? `${formatSignedCurrency(s.monthly_burn_usd, 'USD', 0)}/mo`
      : `${formatSignedCurrency(s.monthly_burn_eur, 'EUR', 0)}/mo`;
  const formatTotalSpend =
    currency === 'EUR'
      ? formatSignedCurrency(s.total_spend_eur, 'EUR', 0)
      : formatSignedCurrency(s.total_spend_usd, 'USD', 0);
  const formatTotalIncome =
    currency === 'EUR'
      ? formatSignedCurrency(s.total_income_eur, 'EUR', 0)
      : formatSignedCurrency(s.total_income_usd, 'USD', 0);
  const formatMonthlyIncome =
    currency === 'EUR'
      ? formatSignedCurrency(monthlyIncomeEur, 'EUR', 0)
      : formatSignedCurrency(s.monthly_income_usd, 'USD', 0);
  const formatNetSavings =
    currency === 'EUR'
      ? formatSignedCurrency(netSavingsEur, 'EUR', 0)
      : formatSignedCurrency(s.net_savings_usd, 'USD', 0);
  const formatCategoryMonthlyAvg = (cat: SpendingCategorySlice) => {
    if (currency === 'EUR') {
      const avgEur = cat.monthly_avg_eur ?? cat.total_eur / monthsDivisor;
      return formatSignedCurrency(avgEur, 'EUR', 0);
    }
    return formatSignedCurrency(cat.monthly_avg_usd, 'USD', 0);
  };

  const savingsColor =
    s.savings_rate_pct === null
      ? undefined
      : s.savings_rate_pct >= 20
        ? 'var(--fp-success)'
        : s.savings_rate_pct >= 0
          ? 'var(--fp-warning)'
          : 'var(--fp-danger)';

  const categoryChartData = spending.by_category.slice(0, 8).map((c) => ({
    category: c.category,
    Spend: chartCcy === 'EUR' ? c.total_eur : c.total_usd,
  }));

  const trendChartData = spending.monthly_trend.map((pt) => ({
    month: pt.month,
    Income: chartCcy === 'EUR' ? pt.income_eur : pt.income_usd,
    Spend: chartCcy === 'EUR' ? pt.spend_eur : pt.spend_usd,
  }));

  const applyFilterChange = async (next: SpendingTabFilters) => {
    setBusyFilters(true);
    setActionError(null);
    try {
      await onChangeFilters(next);
    } catch (err) {
      setActionError(`Could not update spending filters: ${errMsg(err)}`);
    } finally {
      setBusyFilters(false);
    }
  };

  const handleDiscuss = async () => {
    setBusyChat(true);
    setActionError(null);
    try {
      const topCats = spending.by_category
        .slice(0, 5)
        .map((c) => `${c.category}: ${formatMoney(c.total_usd, currency, fx)} (${c.share_pct.toFixed(1)}%)`)
        .join(', ');
      const savingsStr = s.savings_rate_pct !== null ? `${s.savings_rate_pct.toFixed(1)}%` : 'N/A';
      const ctx =
        `Spending Analysis (${filters.window}, ${spending.start_date || 'all'} to ${spending.end_date || 'now'}, ${currency}, FX ${fx.toFixed(4)}): ` +
        `Monthly Burn ${formatPrimaryBurn} (${formatSecondaryBurn}), Monthly Income ${formatMonthlyIncome}, ` +
        `Savings Rate ${savingsStr}, Recurring Monthly ${formatMoney(s.recurring_monthly_usd, currency, fx)} (${spending.recurring_charges.length} subscriptions), ` +
        `Internal/FX Transfers Excluded: ${s.internal_transfers_excluded_count} (${formatMoney(s.internal_transfers_excluded_usd, currency, fx)}). ` +
        `Top categories: ${topCats || 'none'}.`;

      if (bridge.canUpdateContext) {
        await bridge.updateModelContext(ctx);
      }
      if (bridge.canMessage) {
        await bridge.sendMessage(
          `Analyze my ${filters.window} multi-currency spending, monthly burn rate, savings rate, recurring subscriptions, and top expense categories, and suggest practical ways to optimize cash flow.`,
        );
      }
    } catch (err) {
      setActionError(`Could not send spending summary to chat: ${errMsg(err)}`);
    } finally {
      setBusyChat(false);
    }
  };

  const handlePrefillRule = (tx: SpendingTransactionItem) => {
    const rawTarget = (tx.merchant || tx.description || '').trim();
    if (!rawTarget) return;
    const lowerType = tx.tx_type.toLowerCase();
    setRulePattern(escapeRegexLiteral(rawTarget));
    setRuleCategory(tx.category && tx.category !== 'Uncategorized' ? tx.category : '');
    setRuleTxType(lowerType === 'transfer' || lowerType === 'fx_conversion' ? lowerType : '');
    setRuleFeedback(null);
    ruleCategoryRef.current?.focus();
  };

  const handleSaveRule = async (e: React.FormEvent) => {
    e.preventDefault();
    const pattern = rulePattern.trim();
    const category = ruleCategory.trim();
    if (!pattern || !category) {
      setRuleFeedback({
        kind: 'error',
        text: 'Enter both a regex / merchant pattern and a category name.',
      });
      return;
    }

    setBusyRule(true);
    setRuleFeedback(null);
    try {
      await bridge.callServerTool('app_update_category_rule', {
        pattern,
        category,
        tx_type: ruleTxType || null,
      });
      setRulePattern('');
      setRuleCategory('');
      setRuleTxType('');
      try {
        await onRefresh();
        setRuleFeedback({
          kind: 'status',
          text: `Saved rule '${pattern}' → '${category}' and refreshed spending categories.`,
        });
      } catch (refreshErr) {
        setRuleFeedback({
          kind: 'error',
          text: `Saved rule '${pattern}' → '${category}', but could not refresh spending data: ${errMsg(refreshErr)}`,
        });
      }
    } catch (err) {
      setRuleFeedback({
        kind: 'error',
        text: `Could not save category rule: ${errMsg(err)}`,
      });
    } finally {
      setBusyRule(false);
    }
  };

  return (
    <>
      <div className="fp-card">
        <div className="fp-card-header">
          <h3 className="fp-card-title">
            <Receipt size={13} aria-hidden="true" style={{ verticalAlign: 'middle' }} /> Banking &
            Multi-Currency Spending
          </h3>
          {bridge.canMessage && (
            <button
              type="button"
              className="fp-btn fp-btn--primary"
              disabled={busyChat}
              onClick={handleDiscuss}
            >
              <MessageSquare size={13} aria-hidden="true" /> Discuss Spending in Chat
            </button>
          )}
        </div>

        <div className="fp-form-row" role="group" aria-label="Spending Window Selector">
          <span className="fp-kpi-sub">Window:</span>
          {WINDOWS.map((w) => (
            <button
              key={w}
              type="button"
              disabled={busyFilters}
              aria-pressed={filters.window === w}
              className={`fp-btn ${filters.window === w ? 'fp-btn--primary' : ''}`}
              onClick={() => applyFilterChange({ ...filters, window: w })}
            >
              {w}
            </button>
          ))}
          <label className="fp-kpi-sub" style={{ display: 'inline-flex', alignItems: 'center', gap: 4, marginLeft: 6 }}>
            <input
              type="checkbox"
              disabled={busyFilters}
              checked={filters.include_pending}
              onChange={(e) => applyFilterChange({ ...filters, include_pending: e.target.checked })}
            />
            Include pending
          </label>
        </div>

        {actionError && (
          <div role="alert" className="fp-alert fp-alert--danger">
            {actionError}
          </div>
        )}

        <div className="fp-kpi-sub">
          {spending.start_date && spending.end_date
            ? `Period: ${spending.start_date} → ${spending.end_date} (${spending.months_covered.toFixed(1)} months • Display ${chartCcy} • FX ${fx.toFixed(4)} USD/EUR)`
            : `Display ${chartCcy} • FX ${fx.toFixed(4)} USD/EUR • Sync banks/cards or load demo data to populate spending.`}
        </div>
      </div>

      <div className="fp-grid">
        <div className="fp-card">
          <div className="fp-card-title">Monthly Burn Rate</div>
          <div className="fp-kpi-value">{formatPrimaryBurn}</div>
          <div className="fp-kpi-sub">
            {formatSecondaryBurn} • Total {formatTotalSpend}
          </div>
        </div>

        <div className="fp-card">
          <div className="fp-card-title">Monthly Income</div>
          <div className="fp-kpi-value" style={{ color: 'var(--fp-success)' }}>
            {formatMonthlyIncome}
          </div>
          <div className="fp-kpi-sub">
            Total {formatTotalIncome} • Net {formatNetSavings}
          </div>
        </div>

        <div className="fp-card">
          <div className="fp-card-title">Savings Rate</div>
          <div className="fp-kpi-value" style={{ color: savingsColor }}>
            {s.savings_rate_pct !== null && Number.isFinite(s.savings_rate_pct)
              ? `${s.savings_rate_pct.toFixed(1)}%`
              : '—'}
          </div>
          <div className="fp-kpi-sub">
            {s.savings_rate_pct !== null ? '(Income − Spend) / Income' : 'No living income recorded'}
          </div>
        </div>

        <div className="fp-card">
          <div className="fp-card-title">Recurring Monthly</div>
          <div className="fp-kpi-value">{formatMoney(s.recurring_monthly_usd, currency, fx)}</div>
          <div className="fp-kpi-sub">
            {spending.recurring_charges.length} recurring charge
            {spending.recurring_charges.length === 1 ? '' : 's'} detected
          </div>
        </div>

        <div className="fp-card">
          <div className="fp-card-title">Internal & FX Transfers Excluded</div>
          <div className="fp-kpi-value">{s.internal_transfers_excluded_count}</div>
          <div className="fp-kpi-sub">
            {formatMoney(s.internal_transfers_excluded_usd, currency, fx)} excluded from burn
          </div>
        </div>
      </div>

      {spending.warnings.length > 0 && (
        <div className="fp-alert fp-alert--warn">
          <strong>
            <AlertTriangle size={13} aria-hidden="true" style={{ verticalAlign: 'middle' }} /> Spending & FX Notes
          </strong>
          {spending.warnings.map((w, idx) => (
            <span key={`${idx}-${w}`} className="fp-muted">
              • {w}
            </span>
          ))}
        </div>
      )}

      <div className="fp-grid-2">
        <div className="fp-card">
          <h3 className="fp-card-title">Category Spend ({chartCcy})</h3>
          {categoryChartData.length === 0 ? (
            <p className="fp-muted" style={{ margin: 0 }}>
              No categorized spending transactions in this window.
            </p>
          ) : (
            <div style={{ width: '100%', height: 230 }}>
              <ResponsiveContainer>
                <BarChart data={categoryChartData}>
                  <CartesianGrid strokeDasharray="3 3" opacity={0.25} />
                  <XAxis dataKey="category" tick={{ fontSize: 10 }} />
                  <YAxis
                    tick={{ fontSize: 10 }}
                    tickFormatter={(v) => `${chartCcy === 'EUR' ? '€' : '$'}${Math.round(Number(v))}`}
                  />
                  <Tooltip
                    formatter={(val: unknown) =>
                      typeof val === 'number' && Number.isFinite(val)
                        ? formatSignedCurrency(val, chartCcy, 0)
                        : String(val ?? '—')
                    }
                  />
                  <Bar dataKey="Spend" fill="#0d9488" radius={[4, 4, 0, 0]} />
                </BarChart>
              </ResponsiveContainer>
            </div>
          )}
        </div>

        <div className="fp-card">
          <h3 className="fp-card-title">Monthly Income vs. Spend ({chartCcy})</h3>
          {trendChartData.length === 0 ? (
            <p className="fp-muted" style={{ margin: 0 }}>
              No monthly cash-flow history available in this window.
            </p>
          ) : (
            <div style={{ width: '100%', height: 230 }}>
              <ResponsiveContainer>
                <BarChart data={trendChartData}>
                  <CartesianGrid strokeDasharray="3 3" opacity={0.25} />
                  <XAxis dataKey="month" tick={{ fontSize: 10 }} />
                  <YAxis
                    tick={{ fontSize: 10 }}
                    tickFormatter={(v) => `${chartCcy === 'EUR' ? '€' : '$'}${Math.round(Number(v))}`}
                  />
                  <Tooltip
                    formatter={(val: unknown) =>
                      typeof val === 'number' && Number.isFinite(val)
                        ? formatSignedCurrency(val, chartCcy, 0)
                        : String(val ?? '—')
                    }
                  />
                  <Legend wrapperStyle={{ fontSize: 11 }} />
                  <Bar dataKey="Income" fill="#0d9488" radius={[4, 4, 0, 0]} />
                  <Bar dataKey="Spend" fill="#f59e0b" radius={[4, 4, 0, 0]} />
                </BarChart>
              </ResponsiveContainer>
            </div>
          )}
        </div>
      </div>

      <div className="fp-grid-2">
        <div className="fp-card">
          <div className="fp-card-header">
            <h3 className="fp-card-title">
              <Repeat size={13} aria-hidden="true" style={{ verticalAlign: 'middle' }} /> Recurring
              Subscriptions & Bills ({spending.recurring_charges.length})
            </h3>
            <span className="fp-kpi-sub">
              {formatMoney(s.recurring_monthly_usd, currency, fx)}/mo
            </span>
          </div>

          {spending.recurring_charges.length === 0 ? (
            <p className="fp-muted" style={{ margin: 0 }}>
              No recurring charges detected yet (requires ≥ 3 regular occurrences).
            </p>
          ) : (
            <div className="fp-table-wrap">
              <table className="fp-table">
                <thead>
                  <tr>
                    <th>Merchant</th>
                    <th>Cadence</th>
                    <th className="num">Avg ({currency})</th>
                    <th className="num">Annualized</th>
                    <th className="num">Count</th>
                    <th>Last Date</th>
                  </tr>
                </thead>
                <tbody>
                  {spending.recurring_charges.map((rec, idx) => (
                    <tr key={`${rec.merchant}-${rec.cadence}-${idx}`}>
                      <td>
                        <strong>{rec.merchant}</strong>
                        <div className="fp-kpi-sub">{rec.category}</div>
                      </td>
                      <td>
                        <span className="fp-badge fp-badge--readonly">{formatCadence(rec.cadence)}</span>
                      </td>
                      <td className="num">{formatMoney(rec.avg_amount_usd, currency, fx)}</td>
                      <td className="num">{formatMoney(rec.annualized_usd, currency, fx)}</td>
                      <td className="num">{rec.occurrences}</td>
                      <td className="fp-muted">{rec.last_date}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </div>

        <div className="fp-card">
          <div className="fp-card-header">
            <h3 className="fp-card-title">Spend by Currency</h3>
            <span className="fp-kpi-sub">{spending.by_currency.length} currencies</span>
          </div>

          {spending.by_currency.length === 0 ? (
            <p className="fp-muted" style={{ margin: 0 }}>
              No multi-currency spending breakdown available yet.
            </p>
          ) : (
            <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
              {spending.by_currency.map((slice) => (
                <div key={slice.currency}>
                  <div style={{ display: 'flex', justifyContent: 'space-between', fontSize: 12 }}>
                    <strong>{slice.currency}</strong>
                    <span className="fp-muted">
                      {slice.share_pct.toFixed(1)}% ({formatLocalAmount(slice.spend_local, slice.currency, 0)} ≈{' '}
                      {formatMoney(slice.spend_usd, currency, fx)})
                    </span>
                  </div>
                  <div className="fp-bar-track" aria-hidden="true">
                    <div
                      className="fp-bar-fill"
                      style={{ width: `${Math.min(100, Math.max(2, slice.share_pct))}%` }}
                    />
                  </div>
                </div>
              ))}
            </div>
          )}

          {spending.by_category.length > 0 && (
            <div style={{ borderTop: '1px solid var(--fp-border)', paddingTop: 8, marginTop: 4 }}>
              <div className="fp-card-title" style={{ marginBottom: 6 }}>
                Top Categories (Monthly Avg)
              </div>
              <div className="fp-table-wrap">
                <table className="fp-table">
                  <thead>
                    <tr>
                      <th>Category</th>
                      <th className="num">Share</th>
                      <th className="num">Monthly Avg</th>
                      <th className="num">Txs</th>
                    </tr>
                  </thead>
                  <tbody>
                    {spending.by_category.slice(0, 6).map((cat) => (
                      <tr key={cat.category}>
                        <td>
                          <strong>{cat.category}</strong>
                        </td>
                        <td className="num">{cat.share_pct.toFixed(1)}%</td>
                        <td className="num">{formatCategoryMonthlyAvg(cat)}</td>
                        <td className="num">{cat.tx_count}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </div>
          )}
        </div>
      </div>

      <div className="fp-card">
        <div className="fp-card-header">
          <h3 className="fp-card-title">
            Transactions & Inline Category Rule Editor ({filteredTransactions.length} shown of{' '}
            {spending.transactions_total_count})
          </h3>
          <span className="fp-badge">{spending.category_rules.length} Rules</span>
        </div>

        <form
          className="fp-form-row"
          onSubmit={handleSaveRule}
          aria-label="Add or Update Category Rule"
          style={{ paddingBottom: 6, borderBottom: '1px solid var(--fp-border)' }}
        >
          <input
            type="text"
            aria-label="Regex / Merchant Pattern"
            className="fp-input"
            style={{ flex: '1 1 200px' }}
            placeholder="Regex / Merchant Pattern (e.g. mercadona|carrefour)"
            value={rulePattern}
            onChange={(e) => setRulePattern(e.target.value)}
          />
          <input
            ref={ruleCategoryRef}
            type="text"
            aria-label="Category"
            className="fp-input"
            style={{ flex: '1 1 140px' }}
            placeholder="Category (e.g. Groceries)"
            value={ruleCategory}
            onChange={(e) => setRuleCategory(e.target.value)}
          />
          <select
            aria-label="Rule Transaction Type"
            className="fp-select"
            value={ruleTxType}
            onChange={(e) => setRuleTxType(e.target.value)}
          >
            <option value="">Type: Any</option>
            <option value="spend">Type: Spend</option>
            <option value="income">Type: Income</option>
            <option value="transfer">Type: Transfer</option>
            <option value="fx_conversion">Type: FX Conversion</option>
          </select>
          <button type="submit" className="fp-btn fp-btn--primary" disabled={busyRule}>
            <Plus size={13} aria-hidden="true" /> {busyRule ? 'Saving...' : 'Save Rule'}
          </button>
        </form>

        {ruleFeedback && (
          <div
            role={ruleFeedback.kind === 'error' ? 'alert' : 'status'}
            aria-live="polite"
            className={`fp-alert ${ruleFeedback.kind === 'error' ? 'fp-alert--danger' : ''}`}
          >
            {ruleFeedback.text}
          </div>
        )}

        {spending.category_rules.length > 0 && (
          <div className="fp-form-row" aria-label="Active Category Rules">
            <span className="fp-kpi-sub">Active rules:</span>
            {spending.category_rules.slice(0, 8).map((r) => (
              <span key={String(r.id)} className="fp-badge">
                <code>{r.pattern}</code> → {r.category}
              </span>
            ))}
          </div>
        )}

        <div className="fp-form-row">
          <div style={{ display: 'inline-flex', alignItems: 'center', gap: 6, flex: '1 1 240px' }}>
            <Search size={13} aria-hidden="true" className="fp-muted" />
            <input
              type="search"
              aria-label="Search transactions"
              className="fp-input"
              style={{ flex: 1 }}
              placeholder="Search merchant, description, category, or account..."
              value={searchQuery}
              onChange={(e) => setSearchQuery(e.target.value)}
            />
          </div>
          <label className="fp-kpi-sub" style={{ display: 'inline-flex', alignItems: 'center', gap: 4 }}>
            <input
              type="checkbox"
              checked={showInternalTransfers}
              onChange={(e) => setShowInternalTransfers(e.target.checked)}
            />
            <ArrowLeftRight size={12} aria-hidden="true" /> Show Internal Transfers ({internalCountInList})
          </label>
        </div>

        {filteredTransactions.length === 0 ? (
          <p className="fp-muted" style={{ margin: 0 }}>
            No transactions match the current search or transfer filter.
          </p>
        ) : (
          <div className="fp-table-wrap">
            <table className="fp-table">
              <thead>
                <tr>
                  <th>Date</th>
                  <th>Account</th>
                  <th>Merchant / Description</th>
                  <th>Category</th>
                  <th className="num">Local</th>
                  <th className="num">Amount ({currency})</th>
                  <th>Rule</th>
                </tr>
              </thead>
              <tbody>
                {filteredTransactions.map((tx) => {
                  const isTransfer = Boolean(tx.is_internal_transfer);
                  const isRecurring = Boolean(tx.is_recurring);
                  const displayVal =
                    currency === 'EUR'
                      ? formatSignedCurrency(tx.amount_eur, 'EUR', 2)
                      : formatSignedCurrency(tx.amount_usd, 'USD', 2);
                  return (
                    <tr key={String(tx.id)}>
                      <td className="fp-muted">{tx.booking_date}</td>
                      <td>{tx.account_name}</td>
                      <td style={{ whiteSpace: 'normal' }}>
                        <div style={{ display: 'flex', flexWrap: 'wrap', alignItems: 'center', gap: 4 }}>
                          <strong>{tx.merchant || tx.description || '—'}</strong>
                          {isTransfer && (
                            <span className="fp-badge fp-badge--warn">Internal / FX Transfer</span>
                          )}
                          {isRecurring && (
                            <span className="fp-badge fp-badge--readonly">Recurring</span>
                          )}
                          {tx.tx_type.toLowerCase() === 'pending' && (
                            <span className="fp-badge">Pending</span>
                          )}
                        </div>
                        {tx.description && tx.description !== tx.merchant && (
                          <div className="fp-kpi-sub">{tx.description}</div>
                        )}
                      </td>
                      <td>
                        <span className="fp-badge">{tx.category}</span>
                      </td>
                      <td className="num">{formatLocalAmount(tx.amount_local, tx.currency, 2)}</td>
                      <td
                        className="num"
                        style={{
                          color: tx.amount_usd > 0 ? 'var(--fp-success)' : undefined,
                          fontWeight: 600,
                        }}
                      >
                        {displayVal}
                      </td>
                      <td>
                        <button
                          type="button"
                          className="fp-btn"
                          aria-label={`Create Rule for ${tx.merchant || tx.description || String(tx.id)}`}
                          onClick={() => handlePrefillRule(tx)}
                        >
                          Create Rule
                        </button>
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        )}
      </div>

      <div className="fp-alert" role="note" aria-label="Spending Advisory Disclaimer">
        <span className="fp-muted">{spending.advisory_disclaimer || DEFAULT_DISCLAIMER}</span>
      </div>
    </>
  );
};
