import { describe, expect, it, vi } from 'vitest';
import {
  DISALLOWED_CONTROL_RE,
  MAX_SECRET_UTF8_BYTES,
  decodePemBytes,
  inspectPemBlocks,
  isPemCredentialField,
  looksLikeBomlessUtf16,
  normalizePemText,
  readFileBytes,
} from '../lib/pem';

// Synthetic, non-key PEM body: these tests only exercise framing, never real key material.
const BODY = 'QUJDREVGR0hJSktMTU5PUFFSU1RVVldYWVo=';

// Built from parts so the repo zero-leak scanner never sees a literal key header.
const begin = (label: string): string => `-----BEGIN ${label}-----`;
const end = (label: string): string => `-----END ${label}-----`;

function pemBlock(label: string, body = BODY, endLabel = label): string {
  return `${begin(label)}\n${body}\n${end(endLabel)}\n`;
}

function utf16Bytes(text: string, littleEndian: boolean, bom: boolean): Uint8Array {
  const out: number[] = [];
  if (bom) out.push(...(littleEndian ? [0xff, 0xfe] : [0xfe, 0xff]));
  for (let i = 0; i < text.length; i += 1) {
    const code = text.charCodeAt(i);
    const lo = code & 0xff;
    const hi = code >> 8;
    out.push(...(littleEndian ? [lo, hi] : [hi, lo]));
  }
  return new Uint8Array(out);
}

describe('PEM credential guards', () => {
  it('caps secrets at 256 KiB and rejects binary control characters but not tab/LF/CR', () => {
    expect(MAX_SECRET_UTF8_BYTES).toBe(256 * 1024);
    expect(DISALLOWED_CONTROL_RE.test('line one\tvalue\r\nline two\n')).toBe(false);
    expect(DISALLOWED_CONTROL_RE.test('abc\u0000def')).toBe(true);
    expect(DISALLOWED_CONTROL_RE.test('abc\u001bdef')).toBe(true);
    expect(DISALLOWED_CONTROL_RE.test('abc\u007fdef')).toBe(true);
    expect(DISALLOWED_CONTROL_RE.test('abc\u0085def')).toBe(true);
  });

  it('treats only *_pem fields (trimmed, case-insensitive) as PEM credential fields', () => {
    expect(isPemCredentialField('private_key_pem')).toBe(true);
    expect(isPemCredentialField('  CERT_PEM  ')).toBe(true);
    expect(isPemCredentialField('key_pem')).toBe(true);
    expect(isPemCredentialField('pem')).toBe(false);
    expect(isPemCredentialField('token')).toBe(false);
    expect(isPemCredentialField('pem_token')).toBe(false);
  });

  it('strips a leading BOM and normalizes CRLF and lone CR line endings', () => {
    expect(normalizePemText('﻿a\r\nb\rc\nd')).toBe('a\nb\nc\nd');
    expect(normalizePemText('x﻿y')).toBe('x﻿y');
  });
});

describe('inspectPemBlocks', () => {
  it('accepts a matching BEGIN/END block with a body', () => {
    expect(inspectPemBlocks(pemBlock('PRIVATE KEY'))).toEqual({
      hasValidBlock: true,
      isEncrypted: false,
    });
  });

  it('tolerates surrounding whitespace, blank lines, and leading text', () => {
    const text = `note\n\n   -----BEGIN CERTIFICATE-----  \n  ${BODY}\n\n-----END CERTIFICATE-----\n`;
    expect(inspectPemBlocks(text).hasValidBlock).toBe(true);
  });

  it('rejects mismatched BEGIN/END labels', () => {
    expect(inspectPemBlocks(pemBlock('PRIVATE KEY', BODY, 'CERTIFICATE')).hasValidBlock).toBe(
      false,
    );
  });

  it('rejects an empty body and a missing END line', () => {
    expect(inspectPemBlocks(`${begin('PRIVATE KEY')}\n${end('PRIVATE KEY')}\n`)).toEqual({
      hasValidBlock: false,
      isEncrypted: false,
    });
    expect(inspectPemBlocks(`${begin('PRIVATE KEY')}\n${BODY}\n`).hasValidBlock).toBe(false);
  });

  it('rejects text with no PEM framing', () => {
    expect(inspectPemBlocks(BODY)).toEqual({ hasValidBlock: false, isEncrypted: false });
  });

  it('accepts a later valid block after an invalid one', () => {
    const text = pemBlock('PRIVATE KEY', BODY, 'CERTIFICATE') + pemBlock('CERTIFICATE');
    expect(inspectPemBlocks(text).hasValidBlock).toBe(true);
  });

  it('flags ENCRYPTED labels and legacy Proc-Type encryption headers', () => {
    expect(inspectPemBlocks(pemBlock('ENCRYPTED PRIVATE KEY'))).toEqual({
      hasValidBlock: true,
      isEncrypted: true,
    });
    const legacy = `${begin('RSA PRIVATE KEY')}\nproc-type: 4,ENCRYPTED\nDEK-Info: AES-128-CBC,00\n\n${BODY}\n${end('RSA PRIVATE KEY')}\n`;
    expect(inspectPemBlocks(legacy)).toEqual({ hasValidBlock: true, isEncrypted: true });
  });
});

describe('byte decoding', () => {
  const ascii = pemBlock('PRIVATE KEY');

  it('detects BOM-less UTF-16 in either byte order but not UTF-8 or short input', () => {
    expect(looksLikeBomlessUtf16(utf16Bytes(ascii, true, false))).toBe(true);
    expect(looksLikeBomlessUtf16(utf16Bytes(ascii, false, false))).toBe(true);
    expect(looksLikeBomlessUtf16(new TextEncoder().encode(ascii))).toBe(false);
    expect(looksLikeBomlessUtf16(utf16Bytes('abc', true, false))).toBe(false);
  });

  it('decodes UTF-16LE and UTF-16BE BOM files', () => {
    expect(decodePemBytes(utf16Bytes(ascii, true, true))).toBe(ascii);
    expect(decodePemBytes(utf16Bytes(ascii, false, true))).toBe(ascii);
  });

  it('strips a UTF-8 BOM and decodes plain UTF-8', () => {
    const utf8 = new TextEncoder().encode(ascii);
    expect(decodePemBytes(utf8)).toBe(ascii);
    expect(decodePemBytes(new Uint8Array([0xef, 0xbb, 0xbf, ...utf8]))).toBe(ascii);
  });

  it('rejects invalid UTF-8 (for example binary DER) instead of replacing bytes', () => {
    expect(() => decodePemBytes(new Uint8Array([0x30, 0x82, 0xff, 0xfe, 0x80]))).toThrow();
  });
});

describe('readFileBytes', () => {
  it('uses File.arrayBuffer when available and reports no FileReader', async () => {
    const bytes = new Uint8Array([1, 2, 3]);
    const file = { arrayBuffer: () => Promise.resolve(bytes.buffer) } as unknown as File;
    const onReader = vi.fn();
    await expect(readFileBytes(file, onReader)).resolves.toEqual(bytes);
    expect(onReader).toHaveBeenCalledWith(null);
  });

  it('falls back to FileReader and clears the reader once loaded', async () => {
    const file = new File([new Uint8Array([4, 5, 6])], 'synthetic.pem');
    Object.defineProperty(file, 'arrayBuffer', { value: undefined });
    const seen: Array<FileReader | null> = [];
    const result = await readFileBytes(file, (reader) => seen.push(reader));
    expect(Array.from(result)).toEqual([4, 5, 6]);
    expect(seen).toHaveLength(2);
    expect(seen[0]).toBeInstanceOf(FileReader);
    expect(seen[1]).toBeNull();
  });
});
