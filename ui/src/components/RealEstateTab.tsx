import React, { useState } from 'react';
import {
  AlertTriangle,
  Building2,
  CheckCircle2,
  ExternalLink,
  Home,
  MessageSquare,
  ShieldCheck,
} from 'lucide-react';
import { CurrencyCode, HostBridge, formatMoney, formatSignedCurrency } from '../types';

export interface MortgageSummary {
  id: number | string;
  servicer: string | null;
  currency: string;
  principal_balance_local: number;
  principal_balance_usd: number;
  interest_rate_pct: number;
  monthly_pi_local: number;
  monthly_pi_usd: number;
  maturity_date: string | null;
  projected_payoff_date: string | null;
  months_remaining: number | null;
  total_interest_remaining_usd: number | null;
  amortizing?: boolean;
}

export interface PropertyStatementRef {
  month: string;
  source: string;
  gross_rent: number;
  noi: number;
  net_cashflow: number;
  checksum_verified: boolean | null;
  source_document_id: number | string | null;
  filename: string | null;
  source_url: string | null;
}

export interface PrimaryResidenceItem {
  id: number | string;
  name: string;
  property_role: string;
  country: string;
  currency: string;
  estimated_value_local: number;
  estimated_value_usd: number;
  mortgage_balance_usd: number;
  equity_usd: number;
  ltv_pct: number | null;
  annual_carrying_cost_usd: number;
  mortgages: MortgageSummary[];
  excluded_from_rental_noi: boolean;
}

export interface RentalPropertyItem {
  id: number | string;
  name: string;
  property_role: 'managed_rental' | 'self_managed_rental' | string;
  property_manager: string | null;
  country: string;
  currency: string;
  estimated_value_local: number;
  estimated_value_usd: number;
  mortgage_balance_usd: number;
  equity_usd: number;
  ltv_pct: number | null;
  cashflow_basis: string;
  months_observed: number;
  annual_gross_rent_usd: number;
  annual_operating_expenses_usd: number;
  annual_noi_usd: number;
  annual_capex_usd: number;
  annual_debt_service_usd: number;
  annual_net_cashflow_usd: number;
  cap_rate_pct: number | null;
  cash_on_equity_roe_pct: number | null;
  dscr: number | null;
  mortgages: MortgageSummary[];
  recent_statements: PropertyStatementRef[];
}

export interface RealEstateSummaryReport {
  display_currency: CurrencyCode;
  fx_usd_per_eur: number;
  fx_as_of: string;
  summary: {
    total_real_estate_value_usd: number;
    total_mortgage_debt_usd: number;
    primary_residence_equity_usd: number;
    rental_equity_usd: number;
    rental_annual_noi_usd: number;
    rental_annual_debt_service_usd: number;
    rental_annual_net_cashflow_usd: number;
    portfolio_cap_rate_pct: number | null;
    portfolio_roe_pct: number | null;
    rental_count: number;
    primary_residence_count: number;
  };
  primary_residences: PrimaryResidenceItem[];
  rentals: RentalPropertyItem[];
  warnings: string[];
  advisory_disclaimer: string;
}

export interface RealEstateTabProps {
  realEstate: RealEstateSummaryReport | null;
  currency: CurrencyCode;
  bridge: HostBridge;
}

const DEFAULT_DISCLAIMER =
  'Real estate analytics and mortgage amortization schedules are deterministic estimates from local ledger records and ingested owner statements. Verify property tax, depreciation, and loan payoff quotes with your CPA and lender.';

function fmtPct(val: number | null | undefined, decimals = 1): string {
  if (val === null || val === undefined || !Number.isFinite(val)) return '—';
  return `${val.toFixed(decimals)}%`;
}

function formatLocalAmount(amount: number, currencyCode: string, decimals = 0): string {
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

function formatBasisLabel(basis: string): string {
  switch (basis.toLowerCase()) {
    case 'estimated_targets':
      return 'Estimated Targets';
    case 'observed_statements':
    case 'owner_statements':
    case 'property_cashflows':
      return 'Owner Statements';
    case 'bank_transactions':
      return 'Bank Transactions';
    default:
      return basis.replace(/_/g, ' ').replace(/\b\w/g, (ch) => ch.toUpperCase());
  }
}

function dscrColor(dscr: number | null): string | undefined {
  if (dscr === null || !Number.isFinite(dscr)) return undefined;
  if (dscr >= 1.25) return 'var(--fp-success)';
  if (dscr >= 1.0) return 'var(--fp-warning)';
  return 'var(--fp-danger)';
}

export const RealEstateTab: React.FC<RealEstateTabProps> = ({ realEstate, currency, bridge }) => {
  const [busyChat, setBusyChat] = useState(false);
  const [actionError, setActionError] = useState<string | null>(null);

  if (!realEstate) {
    return (
      <div className="fp-card">
        <p className="fp-muted">Loading Real Estate & Mortgage analytics...</p>
      </div>
    );
  }

  const fx = realEstate.fx_usd_per_eur || 1.1;
  const s = realEstate.summary;
  const errMsg = (err: unknown) => (err instanceof Error ? err.message : String(err));

  const handleOpenLink = async (url: string) => {
    setActionError(null);
    try {
      await bridge.openLink(url);
    } catch (err) {
      setActionError(`Could not open statement link: ${errMsg(err)}`);
    }
  };

  const handleDiscuss = async () => {
    setBusyChat(true);
    setActionError(null);
    try {
      const rentalBrief = realEstate.rentals
        .map(
          (r) =>
            `${r.name} (${r.property_role}): NOI ${formatMoney(r.annual_noi_usd, currency, fx)}, Net CF ${formatMoney(r.annual_net_cashflow_usd, currency, fx)}, Cap ${fmtPct(r.cap_rate_pct)}, ROE ${fmtPct(r.cash_on_equity_roe_pct)}, DSCR ${r.dscr !== null ? `${r.dscr.toFixed(2)}x` : 'Free & Clear'}`,
        )
        .join('; ');
      const ctx =
        `Real Estate Summary (${currency}, FX ${fx.toFixed(4)}): Total RE Value ${formatMoney(s.total_real_estate_value_usd, currency, fx)}, ` +
        `Total Mortgage Debt ${formatMoney(s.total_mortgage_debt_usd, currency, fx)}, Primary Residence Equity ${formatMoney(s.primary_residence_equity_usd, currency, fx)} (excluded from rental NOI), ` +
        `Rental Equity ${formatMoney(s.rental_equity_usd, currency, fx)}, Rental Annual NOI ${formatMoney(s.rental_annual_noi_usd, currency, fx)} (Cap Rate ${fmtPct(s.portfolio_cap_rate_pct)}), ` +
        `Rental Annual Net Cash Flow ${formatMoney(s.rental_annual_net_cashflow_usd, currency, fx)} (ROE ${fmtPct(s.portfolio_roe_pct)}). ` +
        `Rentals: ${rentalBrief || 'none'}.`;

      if (bridge.canUpdateContext) {
        await bridge.updateModelContext(ctx);
      }
      if (bridge.canMessage) {
        await bridge.sendMessage(
          'Review my real estate portfolio: compare my primary residence mortgage payoff vs. my rental properties (NOI, Cap Rate, ROE, LTV, DSCR, and owner statement checksums), and highlight any underperforming equity or refinancing/paydown opportunities.',
        );
      }
    } catch (err) {
      setActionError(`Could not send real estate summary to chat: ${errMsg(err)}`);
    } finally {
      setBusyChat(false);
    }
  };

  return (
    <>
      <div className="fp-card">
        <div className="fp-card-header">
          <h3 className="fp-card-title">
            <Building2 size={13} aria-hidden="true" style={{ verticalAlign: 'middle' }} /> Real Estate
            Portfolio & Mortgages
          </h3>
          <div className="fp-form-row">
            <span className="fp-badge fp-badge--readonly">
              <ShieldCheck size={12} aria-hidden="true" /> Primary Residence Isolated from Rental NOI
            </span>
            {bridge.canMessage && (
              <button
                type="button"
                className="fp-btn fp-btn--primary"
                disabled={busyChat}
                onClick={handleDiscuss}
              >
                <MessageSquare size={13} aria-hidden="true" /> Discuss Real Estate in Chat
              </button>
            )}
          </div>
        </div>
        <div className="fp-kpi-sub">
          Display {currency} • FX {fx.toFixed(4)} USD/EUR (as of {realEstate.fx_as_of || 'latest'}) •{' '}
          {s.primary_residence_count} primary residence{s.primary_residence_count === 1 ? '' : 's'} &{' '}
          {s.rental_count} rental propert{s.rental_count === 1 ? 'y' : 'ies'}
        </div>
        {actionError && (
          <div role="alert" className="fp-alert fp-alert--danger">
            {actionError}
          </div>
        )}
      </div>

      <div className="fp-grid">
        <div className="fp-card">
          <div className="fp-card-title">Total Real Estate Value</div>
          <div className="fp-kpi-value">{formatMoney(s.total_real_estate_value_usd, currency, fx)}</div>
          <div className="fp-kpi-sub">
            {s.primary_residence_count} primary • {s.rental_count} rental
          </div>
        </div>

        <div className="fp-card">
          <div className="fp-card-title">Total Mortgage Debt</div>
          <div className="fp-kpi-value">{formatMoney(s.total_mortgage_debt_usd, currency, fx)}</div>
          <div className="fp-kpi-sub">
            Rental debt service: {formatMoney(s.rental_annual_debt_service_usd, currency, fx)}/yr
          </div>
        </div>

        <div className="fp-card">
          <div className="fp-card-title">Primary Residence Equity</div>
          <div className="fp-kpi-value">{formatMoney(s.primary_residence_equity_usd, currency, fx)}</div>
          <div className="fp-kpi-sub">Excluded from rental NOI & Cap Rate</div>
        </div>

        <div className="fp-card">
          <div className="fp-card-title">Rental Equity</div>
          <div className="fp-kpi-value">{formatMoney(s.rental_equity_usd, currency, fx)}</div>
          <div className="fp-kpi-sub">{s.rental_count} income-producing asset{s.rental_count === 1 ? '' : 's'}</div>
        </div>

        <div className="fp-card">
          <div className="fp-card-title">Rental Annual NOI & Cap Rate</div>
          <div className="fp-kpi-value" style={{ color: 'var(--fp-success)' }}>
            {formatMoney(s.rental_annual_noi_usd, currency, fx)}
          </div>
          <div className="fp-kpi-sub">Portfolio Cap Rate: {fmtPct(s.portfolio_cap_rate_pct, 2)}</div>
        </div>

        <div className="fp-card">
          <div className="fp-card-title">Rental Net Cash Flow & ROE</div>
          <div
            className="fp-kpi-value"
            style={{
              color: s.rental_annual_net_cashflow_usd >= 0 ? 'var(--fp-success)' : 'var(--fp-danger)',
            }}
          >
            {formatMoney(s.rental_annual_net_cashflow_usd, currency, fx)}
          </div>
          <div className="fp-kpi-sub">Portfolio ROE: {fmtPct(s.portfolio_roe_pct, 2)}</div>
        </div>
      </div>

      {realEstate.warnings.length > 0 && (
        <div className="fp-alert fp-alert--warn">
          <strong>
            <AlertTriangle size={13} aria-hidden="true" style={{ verticalAlign: 'middle' }} /> Real Estate
            Notes
          </strong>
          {realEstate.warnings.map((w, idx) => (
            <span key={`${idx}-${w}`} className="fp-muted">
              • {w}
            </span>
          ))}
        </div>
      )}

      <div className="fp-card">
        <div className="fp-card-header">
          <h3 className="fp-card-title">
            <Home size={13} aria-hidden="true" style={{ verticalAlign: 'middle' }} /> Primary Residence
            ({realEstate.primary_residences.length})
          </h3>
          <span className="fp-badge fp-badge--readonly">Primary Residence — Excluded from Rental NOI</span>
        </div>

        {realEstate.primary_residences.length === 0 ? (
          <p className="fp-muted" style={{ margin: 0 }}>
            No primary residence recorded in the local ledger.
          </p>
        ) : (
          <div className="fp-grid-2">
            {realEstate.primary_residences.map((home) => (
              <div key={String(home.id)} className="fp-alert" style={{ gap: 8 }}>
                <div className="fp-card-header">
                  <strong>{home.name}</strong>
                  <div style={{ display: 'flex', gap: 4, flexWrap: 'wrap' }}>
                    <span className="fp-badge">{home.country}</span>
                    <span className="fp-badge">{home.currency}</span>
                  </div>
                </div>

                <div className="fp-grid">
                  <div>
                    <div className="fp-kpi-sub">Estimated Value</div>
                    <strong>{formatMoney(home.estimated_value_usd, currency, fx)}</strong>
                    {home.currency.toUpperCase() !== currency && (
                      <div className="fp-kpi-sub">
                        ({formatLocalAmount(home.estimated_value_local, home.currency, 0)})
                      </div>
                    )}
                  </div>
                  <div>
                    <div className="fp-kpi-sub">Mortgage Balance</div>
                    <strong>{formatMoney(home.mortgage_balance_usd, currency, fx)}</strong>
                  </div>
                  <div>
                    <div className="fp-kpi-sub">Home Equity</div>
                    <strong style={{ color: 'var(--fp-success)' }}>
                      {formatMoney(home.equity_usd, currency, fx)}
                    </strong>
                  </div>
                  <div>
                    <div className="fp-kpi-sub">LTV / Carrying Cost</div>
                    <strong>{fmtPct(home.ltv_pct)}</strong>
                    <div className="fp-kpi-sub">
                      {formatMoney(home.annual_carrying_cost_usd, currency, fx)}/yr
                    </div>
                  </div>
                </div>

                {home.mortgages.length > 0 && (
                  <div className="fp-table-wrap">
                    <table className="fp-table">
                      <thead>
                        <tr>
                          <th>Servicer</th>
                          <th className="num">Balance</th>
                          <th className="num">APR</th>
                          <th className="num">Monthly P&I</th>
                          <th>Projected Payoff</th>
                          <th className="num">Remaining</th>
                        </tr>
                      </thead>
                      <tbody>
                        {home.mortgages.map((m) => (
                          <tr key={String(m.id)}>
                            <td>{m.servicer || '—'}</td>
                            <td className="num">{formatMoney(m.principal_balance_usd, currency, fx)}</td>
                            <td className="num">{m.interest_rate_pct.toFixed(2)}%</td>
                            <td className="num">{formatMoney(m.monthly_pi_usd, currency, fx)}</td>
                            <td>
                              {m.projected_payoff_date ? (
                                <strong>{m.projected_payoff_date}</strong>
                              ) : (
                                <span className="fp-badge fp-badge--warn">
                                  {m.maturity_date || 'Non-amortizing'}
                                </span>
                              )}
                            </td>
                            <td className="num">
                              {m.months_remaining !== null ? `${m.months_remaining} mo` : '—'}
                            </td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                )}
              </div>
            ))}
          </div>
        )}
      </div>

      <div className="fp-card">
        <div className="fp-card-header">
          <h3 className="fp-card-title">Rental Properties ({realEstate.rentals.length})</h3>
          <span className="fp-kpi-sub">
            Managed (AppFolio / Propertyware) & Self-Managed Income Properties
          </span>
        </div>

        {realEstate.rentals.length === 0 ? (
          <p className="fp-muted" style={{ margin: 0 }}>
            No rental properties configured yet. Add properties or ingest AppFolio / Propertyware owner PDFs.
          </p>
        ) : (
          <div className="fp-grid-2">
            {realEstate.rentals.map((rental) => {
              const isManaged = rental.property_role === 'managed_rental';
              const isEstimated = rental.cashflow_basis.toLowerCase() === 'estimated_targets';
              return (
                <div key={String(rental.id)} className="fp-alert" style={{ gap: 10 }}>
                  <div className="fp-card-header">
                    <div>
                      <strong>{rental.name}</strong>{' '}
                      <span className="fp-kpi-sub">
                        ({rental.country} • {rental.currency})
                      </span>
                    </div>
                    <div style={{ display: 'flex', gap: 4, flexWrap: 'wrap' }}>
                      <span className={`fp-badge ${isManaged ? 'fp-badge--readonly' : ''}`}>
                        {isManaged
                          ? `Managed (${rental.property_manager || 'AppFolio / Propertyware'})`
                          : 'Self-Managed'}
                      </span>
                      <span className={`fp-badge ${isEstimated ? 'fp-badge--warn' : 'fp-badge--ok'}`}>
                        {formatBasisLabel(rental.cashflow_basis)}
                        {rental.months_observed > 0 ? ` (${rental.months_observed}m)` : ''}
                      </span>
                    </div>
                  </div>

                  <div className="fp-grid">
                    <div>
                      <div className="fp-kpi-sub">Value / Equity</div>
                      <strong>{formatMoney(rental.estimated_value_usd, currency, fx)}</strong>
                      <div className="fp-kpi-sub">
                        Eq. {formatMoney(rental.equity_usd, currency, fx)} • LTV {fmtPct(rental.ltv_pct)}
                      </div>
                    </div>
                    <div>
                      <div className="fp-kpi-sub">Annual NOI</div>
                      <strong style={{ color: 'var(--fp-success)' }}>
                        {formatMoney(rental.annual_noi_usd, currency, fx)}
                      </strong>
                      <div className="fp-kpi-sub">Cap Rate {fmtPct(rental.cap_rate_pct, 2)}</div>
                    </div>
                    <div>
                      <div className="fp-kpi-sub">Annual Net Cash Flow</div>
                      <strong
                        style={{
                          color:
                            rental.annual_net_cashflow_usd >= 0 ? 'var(--fp-success)' : 'var(--fp-danger)',
                        }}
                      >
                        {formatMoney(rental.annual_net_cashflow_usd, currency, fx)}
                      </strong>
                      <div className="fp-kpi-sub">ROE {fmtPct(rental.cash_on_equity_roe_pct, 2)}</div>
                    </div>
                    <div>
                      <div className="fp-kpi-sub">DSCR</div>
                      <strong style={{ color: dscrColor(rental.dscr) }}>
                        {rental.dscr !== null ? `${rental.dscr.toFixed(2)}x` : 'Free & Clear'}
                      </strong>
                      <div className="fp-kpi-sub">
                        Debt Svc {formatMoney(rental.annual_debt_service_usd, currency, fx)}/yr
                      </div>
                    </div>
                  </div>

                  <div className="fp-kpi-sub">
                    Gross Rent {formatMoney(rental.annual_gross_rent_usd, currency, fx)} • OpEx{' '}
                    {formatMoney(rental.annual_operating_expenses_usd, currency, fx)} • CapEx{' '}
                    {formatMoney(rental.annual_capex_usd, currency, fx)}
                  </div>

                  {rental.mortgages.length > 0 && (
                    <div className="fp-table-wrap">
                      <table className="fp-table">
                        <thead>
                          <tr>
                            <th>Mortgage Servicer</th>
                            <th className="num">Balance</th>
                            <th className="num">APR</th>
                            <th>Payoff Date</th>
                            <th className="num">Months</th>
                          </tr>
                        </thead>
                        <tbody>
                          {rental.mortgages.map((m) => (
                            <tr key={String(m.id)}>
                              <td>{m.servicer || '—'}</td>
                              <td className="num">{formatMoney(m.principal_balance_usd, currency, fx)}</td>
                              <td className="num">{m.interest_rate_pct.toFixed(2)}%</td>
                              <td>
                                {m.projected_payoff_date ? (
                                  <strong>{m.projected_payoff_date}</strong>
                                ) : (
                                  <span className="fp-badge fp-badge--warn">
                                    {m.maturity_date || 'Non-amortizing'}
                                  </span>
                                )}
                              </td>
                              <td className="num">
                                {m.months_remaining !== null ? `${m.months_remaining} mo` : '—'}
                              </td>
                            </tr>
                          ))}
                        </tbody>
                      </table>
                    </div>
                  )}

                  {rental.recent_statements.length > 0 && (
                    <div className="fp-table-wrap">
                      <table className="fp-table">
                        <thead>
                          <tr>
                            <th>Month</th>
                            <th className="num">Rent ({currency})</th>
                            <th className="num">NOI ({currency})</th>
                            <th className="num">Net CF ({currency})</th>
                            <th>Checksum / Source</th>
                          </tr>
                        </thead>
                        <tbody>
                          {rental.recent_statements.map((stmt, idx) => (
                            <tr key={`${rental.id}-${stmt.month}-${stmt.source_document_id ?? idx}`}>
                              <td className="fp-muted">{stmt.month}</td>
                              <td className="num">{formatMoney(stmt.gross_rent, currency, fx)}</td>
                              <td className="num">{formatMoney(stmt.noi, currency, fx)}</td>
                              <td className="num">{formatMoney(stmt.net_cashflow, currency, fx)}</td>
                              <td>
                                <div style={{ display: 'flex', alignItems: 'center', gap: 4, flexWrap: 'wrap' }}>
                                  {stmt.checksum_verified === true && (
                                    <span className="fp-badge fp-badge--ok">
                                      <CheckCircle2 size={11} aria-hidden="true" /> Checksum OK
                                    </span>
                                  )}
                                  {stmt.checksum_verified === false && (
                                    <span className="fp-badge fp-badge--warn">
                                      <AlertTriangle size={11} aria-hidden="true" /> Checksum Mismatch
                                    </span>
                                  )}
                                  {stmt.source_url && bridge.canOpenLinks ? (
                                    <button
                                      type="button"
                                      className="fp-btn"
                                      onClick={() => handleOpenLink(stmt.source_url!)}
                                    >
                                      <ExternalLink size={11} aria-hidden="true" />{' '}
                                      {stmt.filename || 'Source PDF'}
                                    </button>
                                  ) : (
                                    <span className="fp-kpi-sub">{stmt.filename || stmt.source}</span>
                                  )}
                                </div>
                              </td>
                            </tr>
                          ))}
                        </tbody>
                      </table>
                    </div>
                  )}
                </div>
              );
            })}
          </div>
        )}
      </div>

      <div className="fp-alert" role="note" aria-label="Real Estate Advisory Disclaimer">
        <span className="fp-muted">{realEstate.advisory_disclaimer || DEFAULT_DISCLAIMER}</span>
      </div>
    </>
  );
};
