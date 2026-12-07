import { describe, expect, it } from 'vitest';
import {
  CONTROL_CHAR_RE,
  DEFAULT_FX_USD_PER_EUR,
  errMsg,
  formatBytes,
  formatLocalAmount,
  formatPct,
  resolveFx,
} from '../lib/format';

describe('resolveFx', () => {
  it('keeps finite positive rates', () => {
    expect(resolveFx(1.08)).toBe(1.08);
    expect(resolveFx(0.0001)).toBe(0.0001);
  });

  it.each([0, -1.2, Number.NaN, Number.POSITIVE_INFINITY, Number.NEGATIVE_INFINITY, null, undefined])(
    'falls back to 1.1 for %s',
    (rate) => {
      expect(resolveFx(rate)).toBe(DEFAULT_FX_USD_PER_EUR);
      expect(DEFAULT_FX_USD_PER_EUR).toBe(1.1);
    },
  );
});

describe('formatPct', () => {
  it('formats with fixed decimals and optional sign', () => {
    expect(formatPct(12.345)).toBe('12.3%');
    expect(formatPct(12.345, 2)).toBe('12.35%');
    expect(formatPct(5, 1, true)).toBe('+5.0%');
    expect(formatPct(-5, 1, true)).toBe('-5.0%');
    expect(formatPct(0, 1, true)).toBe('0.0%');
  });

  it.each([null, undefined, Number.NaN, Number.POSITIVE_INFINITY, Number.NEGATIVE_INFINITY])(
    'renders an em dash for %s',
    (val) => {
      expect(formatPct(val)).toBe('—');
    },
  );
});

describe('formatLocalAmount', () => {
  it('uses currency symbols for USD and EUR, including blank and lower-case codes', () => {
    expect(formatLocalAmount(1234.5, 'USD')).toBe('$1,235');
    expect(formatLocalAmount(-1234.5, 'eur', 2)).toBe('-€1,234.50');
    expect(formatLocalAmount(10, '', 2)).toBe('$10.00');
  });

  it('uses £ for GBP and a trailing code for other currencies', () => {
    expect(formatLocalAmount(-99.5, 'GBP', 2)).toBe('-£99.50');
    expect(formatLocalAmount(1500, 'chf')).toBe('1,500 CHF');
  });
});

describe('formatBytes', () => {
  it('switches units at 1024-byte boundaries', () => {
    expect(formatBytes(0)).toBe('0 B');
    expect(formatBytes(1023)).toBe('1023 B');
    expect(formatBytes(1024)).toBe('1.0 KB');
    expect(formatBytes(5 * 1024 * 1024)).toBe('5.00 MB');
  });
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
  });

  it('accepts printable text', () => {
    expect(CONTROL_CHAR_RE.test('VTI Ñandú 123')).toBe(false);
  });
});
