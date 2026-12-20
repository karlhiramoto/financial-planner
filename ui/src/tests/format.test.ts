import { describe, expect, it } from 'vitest';
import {
  CONTROL_CHAR_RE,
  DEFAULT_FX_USD_PER_EUR,
  errMsg,
  formatBytes,
  formatCompactCurrency,
  formatFxPairLabel,
  formatLocalAmount,
  formatPct,
  resolveFx,
  resolveFxRates,
} from '../lib/format';
import { DEFAULT_FX_USD_PER_CCY, formatMoney, formatSignedCurrency } from '../types';

describe('resolveFx', () => {
  it('keeps finite positive rates', () => {
    expect(resolveFx(1.08)).toBe(1.08);
    expect(resolveFx(0.0001)).toBe(0.0001);
  });

  it.each([0, -0, -1.2, Number.NaN, Number.POSITIVE_INFINITY, Number.NEGATIVE_INFINITY, null, undefined])(
    'falls back to 1.1 for %s',
    (rate) => {
      expect(resolveFx(rate)).toBe(DEFAULT_FX_USD_PER_EUR);
      expect(DEFAULT_FX_USD_PER_EUR).toBe(1.1);
    },
  );

  it('picks the first finite positive candidate from fallback args and skips invalid values', () => {
    expect(resolveFx(-1, 1.14)).toBe(1.14);
    expect(resolveFx(Number.POSITIVE_INFINITY, null, 0, Number.NaN, 1.12, 1.18)).toBe(1.12);
    expect(resolveFx(1.09, 1.14)).toBe(1.09);
    expect(resolveFx(null, -0.5, Number.POSITIVE_INFINITY, undefined)).toBe(DEFAULT_FX_USD_PER_EUR);
    expect(resolveFx('1.14' as unknown as number, 1.16)).toBe(1.16);
  });
});

describe('formatPct', () => {
  it('formats with fixed decimals and optional sign', () => {
    expect(formatPct(12.345)).toBe('12.3%');
    expect(formatPct(12.345, 2)).toBe('12.35%');
    expect(formatPct(12.6, 0)).toBe('13%');
    expect(formatPct(5, 1, true)).toBe('+5.0%');
    expect(formatPct(-5, 1, true)).toBe('-5.0%');
    expect(formatPct(0, 1, true)).toBe('0.0%');
  });

  it('clamps negative zero and tiny values that round to zero without +/- sign', () => {
    expect(formatPct(-0)).toBe('0.0%');
    expect(formatPct(-0.01, 1)).toBe('0.0%');
    expect(formatPct(-0.01, 1, true)).toBe('0.0%');
    expect(formatPct(0.01, 1, true)).toBe('0.0%');
    expect(formatPct(-0.4, 0)).toBe('0%');
    expect(formatPct(0.06, 1, true)).toBe('+0.1%');
    expect(formatPct(-0.06, 1, true)).toBe('-0.1%');
  });

  it('clamps out-of-range or non-finite decimals instead of throwing RangeError', () => {
    expect(formatPct(5, -2)).toBe('5%');
    expect(formatPct(5, 25)).toBe(`5.${'0'.repeat(20)}%`);
    expect(formatPct(5, Number.NaN)).toBe('5.0%');
  });

  it.each([null, undefined, Number.NaN, Number.POSITIVE_INFINITY, Number.NEGATIVE_INFINITY])(
    'renders an em dash for %s',
    (val) => {
      expect(formatPct(val)).toBe('—');
    },
  );
});

describe('formatLocalAmount', () => {
  it('uses currency symbols for USD and EUR, including blank, whitespace, nullish, and padded codes', () => {
    expect(formatLocalAmount(1234.5, 'USD')).toBe('$1,235');
    expect(formatLocalAmount(-1234.5, 'eur', 2)).toBe('-€1,234.50');
    expect(formatLocalAmount(10, '', 2)).toBe('$10.00');
    expect(formatLocalAmount(10, '   ', 2)).toBe('$10.00');
    expect(formatLocalAmount(10, ' eur ', 2)).toBe('€10.00');
    expect(formatLocalAmount(10, null, 2)).toBe('$10.00');
    expect(formatLocalAmount(10, undefined, 2)).toBe('$10.00');
  });

  it('uses £, CHF, ¥ for display currencies and a trailing code for other currencies', () => {
    expect(formatLocalAmount(-99.5, 'GBP', 2)).toBe('-£99.50');
    expect(formatLocalAmount(99.5, ' gbp ', 2)).toBe('£99.50');
    expect(formatLocalAmount(1500, 'chf')).toBe('CHF 1,500');
    expect(formatLocalAmount(-1500, ' jpy ', 0)).toBe('-¥1,500');
    expect(formatLocalAmount(1500.75, 'JPY', 2)).toBe('¥1,501');
    expect(formatLocalAmount(1500, 'cad')).toBe('1,500 CAD');
  });

  it('suppresses negative signs when small negative amounts round to zero', () => {
    expect(formatLocalAmount(-0.4, 'USD', 0)).toBe('$0');
    expect(formatLocalAmount(-0.001, 'EUR', 2)).toBe('€0.00');
    expect(formatLocalAmount(-0.001, 'GBP', 2)).toBe('£0.00');
    expect(formatLocalAmount(-0.4, 'CHF', 0)).toBe('CHF 0');
    expect(formatLocalAmount(-0.4, 'JPY', 0)).toBe('¥0');
    expect(formatLocalAmount(-0.4, 'CAD', 0)).toBe('0 CAD');
    expect(formatLocalAmount(-0, 'GBP', 2)).toBe('£0.00');
  });

  it('clamps invalid decimals and renders an em dash for non-finite or nullish amounts', () => {
    expect(formatLocalAmount(12.34, 'USD', -1)).toBe('$12');
    expect(formatLocalAmount(12, 'USD', 25)).toBe(`$12.${'0'.repeat(20)}`);
    expect(formatLocalAmount(12.34, 'USD', Number.NaN)).toBe('$12');
    for (const bad of [null, undefined, Number.NaN, Number.POSITIVE_INFINITY, Number.NEGATIVE_INFINITY]) {
      expect(formatLocalAmount(bad, 'USD')).toBe('—');
      expect(formatLocalAmount(bad, 'GBP', 2)).toBe('—');
      expect(formatLocalAmount(bad, 'CHF', 0)).toBe('—');
    }
  });
});

describe('formatBytes', () => {
  it('switches units at 1024-byte boundaries and avoids 1024.0 KB rounding artifacts', () => {
    expect(formatBytes(0)).toBe('0 B');
    expect(formatBytes(-0)).toBe('0 B');
    expect(formatBytes(1023)).toBe('1023 B');
    expect(formatBytes(1023.4)).toBe('1023 B');
    expect(formatBytes(1023.6)).toBe('1.0 KB');
    expect(formatBytes(1024)).toBe('1.0 KB');
    expect(formatBytes(1048524)).toBe('1023.9 KB');
    expect(formatBytes(1024 * 1024 - 1)).toBe('1.00 MB');
    expect(formatBytes(1024 * 1024)).toBe('1.00 MB');
    expect(formatBytes(5 * 1024 * 1024)).toBe('5.00 MB');
  });

  it.each([-1, -2048, Number.NaN, Number.POSITIVE_INFINITY, Number.NEGATIVE_INFINITY, null, undefined])(
    'renders an em dash for %s',
    (bad) => {
      expect(formatBytes(bad)).toBe('—');
    },
  );
});

describe('errMsg', () => {
  it('returns Error messages and stringifies everything else', () => {
    expect(errMsg(new Error('boom'))).toBe('boom');
    expect(errMsg('plain')).toBe('plain');
    expect(errMsg(42)).toBe('42');
    expect(errMsg(null)).toBe('null');
  });
});

describe('CONTROL_CHAR_RE', () => {
  it.each(['\x00', '\n', '\x1f', '\x7f', '\x85', '\x9f'])('matches control char %#', (ch) => {
    expect(CONTROL_CHAR_RE.test(`a${ch}b`)).toBe(true);
    // Stateless (no /g flag): repeated tests on the same string must stay consistent.
    expect(CONTROL_CHAR_RE.test(`a${ch}b`)).toBe(true);
  });

  it('accepts printable text and boundary non-control code points', () => {
    expect(CONTROL_CHAR_RE.test('VTI Ñandú 123')).toBe(false);
    expect(CONTROL_CHAR_RE.test(' ~ \xa0')).toBe(false);
  });
});

describe('formatMoney', () => {
  it('converts USD to EUR with finite positive FX rates and leaves USD amounts unchanged', () => {
    expect(formatMoney(110_000, 'EUR', 1.25)).toBe('€88,000');
    expect(formatMoney(-110_000, 'EUR', 1.25)).toBe('-€88,000');
    expect(formatMoney(110_000, 'USD', 1.25)).toBe('$110,000');
  });

  it.each([0, -0, -2, Number.NaN, Number.POSITIVE_INFINITY, Number.NEGATIVE_INFINITY])(
    'falls back to 1.1 USD/EUR in EUR mode when FX rate is %s',
    (badFx) => {
      expect(formatMoney(110_000, 'EUR', badFx)).toBe('€100,000');
    },
  );

  it('formats GBP, CHF, and JPY with whole yen and FX rate maps', () => {
    const rates = { USD: 1, EUR: 1.1, GBP: 1.25, CHF: 1.1, JPY: 1 / 150 };
    expect(formatMoney(125_000, 'GBP', rates)).toBe('£100,000');
    expect(formatMoney(110_000, 'CHF', rates)).toBe('CHF 100,000');
    expect(formatMoney(10_000, 'JPY', rates)).toBe('¥1,500,000');
    expect(formatMoney(-10_000, 'JPY', rates)).toBe('-¥1,500,000');
    expect(formatSignedCurrency(1234.56, 'JPY', 2)).toBe('¥1,235');
    expect(formatSignedCurrency(-1234.56, 'CHF', 2)).toBe('-CHF 1,234.56');
  });
});

describe('multi-currency FX helpers', () => {
  it('resolves complete FX maps with defaults for missing or invalid entries', () => {
    const resolved = resolveFxRates({ GBP: 1.28, CHF: -1, JPY: Number.NaN }, 1.09);
    expect(resolved.USD).toBe(1);
    expect(resolved.EUR).toBe(1.09);
    expect(resolved.GBP).toBe(1.28);
    expect(resolved.CHF).toBe(DEFAULT_FX_USD_PER_CCY.CHF);
    expect(resolved.JPY).toBe(DEFAULT_FX_USD_PER_CCY.JPY);
  });

  it('formats FX pair labels with inverted JPY quote', () => {
    const rates = { USD: 1, EUR: 1.1, GBP: 1.28, CHF: 1.13, JPY: 1 / 150 };
    expect(formatFxPairLabel('USD', rates)).toBe('EUR/USD 1.1000');
    expect(formatFxPairLabel('EUR', rates)).toBe('EUR/USD 1.1000');
    expect(formatFxPairLabel('GBP', rates)).toBe('GBP/USD 1.2800');
    expect(formatFxPairLabel('CHF', rates)).toBe('CHF/USD 1.1300');
    expect(formatFxPairLabel('JPY', rates)).toBe('USD/JPY 150.00');
  });

  it('formats compact axis labels for all 5 currencies including JPY', () => {
    expect(formatCompactCurrency(1_500_000, 'USD')).toBe('$1.5M');
    expect(formatCompactCurrency(250_000, 'GBP')).toBe('£250k');
    expect(formatCompactCurrency(-50_000, 'CHF')).toBe('-CHF 50k');
    expect(formatCompactCurrency(150_000_000, 'JPY')).toBe('¥150.0M');
    expect(formatCompactCurrency(1_500_000, 'JPY')).toBe('¥1.5M');
  });
});
