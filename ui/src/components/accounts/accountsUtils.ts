import {
  ACCOUNT_TYPE_OPTIONS,
  AccountDetailItem,
  AccountHoldingItem,
  AccountType,
  AvailableInstitutionItem,
  CurrencyCode,
  FxRatesUsd,
  TAX_BUCKET_OPTIONS,
  TaxBucket,
  convertUsdToDisplay,
  formatSignedCurrency,
} from '../../types';

export const ACCOUNT_TYPE_LABELS: Record<string, string> = Object.fromEntries(
  ACCOUNT_TYPE_OPTIONS.map((opt) => [opt.value, opt.label]),
);

export const DEFAULT_BUCKET_BY_TYPE: Record<string, TaxBucket> = Object.fromEntries(
  ACCOUNT_TYPE_OPTIONS.map((opt) => [opt.value, opt.defaultBucket]),
);

export const TAX_BUCKET_LABELS: Record<string, string> = Object.fromEntries(
  TAX_BUCKET_OPTIONS.map((opt) => [opt.value, opt.label]),
);

export const SYMBOL_CURRENCIES = new Set(['USD', 'EUR', 'GBP', 'JPY']);

export function formatAccountTypeLabel(accountType: string): string {
  return ACCOUNT_TYPE_LABELS[accountType] ?? accountType.replace(/_/g, ' ');
}

export function formatTaxBucketLabel(taxBucket: string): string {
  return TAX_BUCKET_LABELS[taxBucket] ?? taxBucket.replace(/_/g, ' ');
}

export function formatNativeAmount(amount: number, ccy: string, decimals = 2): string {
  const safe = Number.isFinite(amount) ? amount : 0;
  const code = (ccy || 'USD').toUpperCase();
  const effDecimals = code === 'JPY' ? 0 : decimals;
  const abs = Math.abs(safe).toLocaleString('en-US', {
    minimumFractionDigits: effDecimals,
    maximumFractionDigits: effDecimals,
  });
  const isZero = !/[1-9]/.test(abs);
  const sign = safe < 0 && !isZero ? '-' : '';
  if (code === 'USD') return `${sign}$${abs}`;
  if (code === 'EUR') return `${sign}€${abs}`;
  if (code === 'GBP') return `${sign}£${abs}`;
  if (code === 'JPY') return `${sign}¥${abs}`;
  return `${sign}${code} ${abs}`;
}

export function formatDisplayMoney(
  usd: number,
  eur: number | null | undefined,
  currency: CurrencyCode,
  fx: number | FxRatesUsd,
  decimals = 0,
): string {
  if (currency === 'EUR' && typeof eur === 'number' && Number.isFinite(eur)) {
    return formatSignedCurrency(eur, 'EUR', decimals);
  }
  const safeUsd = Number.isFinite(usd) ? usd : 0;
  const val = convertUsdToDisplay(safeUsd, currency, fx);
  return formatSignedCurrency(val, currency, decimals);
}

export function formatQty(qty: number): string {
  if (!Number.isFinite(qty)) return '0';
  if (Math.abs(qty - Math.round(qty)) < 1e-6) {
    return Math.round(qty).toLocaleString('en-US');
  }
  return qty.toLocaleString('en-US', { minimumFractionDigits: 0, maximumFractionDigits: 4 });
}

export function isZeroBalanceAccount(acct: AccountDetailItem): boolean {
  return (
    Math.abs(acct.total_value_usd) < 0.005 &&
    Math.abs(acct.cash_balance_local) < 0.005 &&
    acct.holdings_count === 0 &&
    acct.holdings.length === 0
  );
}

export function countsInNetWorth(acct: AccountDetailItem): boolean {
  return (
    acct.excluded_from_net_worth_reason === null &&
    acct.include_in_net_worth &&
    acct.is_dedup_primary &&
    acct.active
  );
}

export function normalizeAvailableInstId(item: AvailableInstitutionItem & { institution_id?: string }): string {
  return item.id || item.institution_id || '';
}

export function computeVisibleCurrencyTotals(accounts: AccountDetailItem[]): Record<string, number> {
  const map: Record<string, number> = {};
  for (const acct of accounts) {
    if (!countsInNetWorth(acct)) continue;
    const ccy = (acct.currency || 'USD').toUpperCase();
    if (acct.account_group === 'debt') {
      map[ccy] = (map[ccy] ?? 0) - Math.abs(acct.cash_balance_local);
      continue;
    }
    let hadHoldings = false;
    for (const h of acct.holdings) {
      const hCcy = (h.currency || ccy || 'USD').toUpperCase();
      const mvLocal = Number.isFinite(h.market_value_local) ? h.market_value_local : 0;
      if (mvLocal !== 0) {
        map[hCcy] = (map[hCcy] ?? 0) + mvLocal;
        hadHoldings = true;
      }
    }
    if (Math.abs(acct.cash_balance_local) > 1e-9 || !hadHoldings) {
      map[ccy] = (map[ccy] ?? 0) + acct.cash_balance_local;
    }
  }
  return map;
}

export function matchesAccountMeta(acct: AccountDetailItem, q: string): boolean {
  const haystacks = [
    acct.effective_name,
    acct.display_name ?? '',
    acct.name,
    acct.account_suffix ?? '',
    acct.external_id ?? '',
    acct.account_type,
    formatAccountTypeLabel(acct.account_type),
    acct.tax_bucket,
    acct.currency,
    acct.institution_name,
  ];
  return haystacks.some((s) => s.toLowerCase().includes(q));
}

export function matchesHolding(h: AccountHoldingItem, q: string): boolean {
  const haystacks = [h.ticker, h.normalized_ticker, h.name, h.asset_category, h.currency];
  return haystacks.some((s) => (s || '').toLowerCase().includes(q));
}

export function isKnownAccountType(val: string): val is AccountType {
  return ACCOUNT_TYPE_OPTIONS.some((o) => o.value === val);
}

export function isKnownTaxBucket(val: string): val is TaxBucket {
  return TAX_BUCKET_OPTIONS.some((o) => o.value === val);
}
