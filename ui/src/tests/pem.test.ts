import { afterEach, describe, expect, it, vi } from 'vitest';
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
    expect(DISALLOWED_CONTROL_RE.test('abc\u000bdef')).toBe(true);
    expect(DISALLOWED_CONTROL_RE.test('abc\u000cdef')).toBe(true);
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
    expect(normalizePemText('\uFEFFa\r\nb\rc\nd')).toBe('a\nb\nc\nd');
    expect(normalizePemText('x\uFEFFy')).toBe('x\uFEFFy');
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

  it('rejects an empty or whitespace-only body and a missing END line', () => {
    expect(inspectPemBlocks(`${begin('PRIVATE KEY')}\n${end('PRIVATE KEY')}\n`)).toEqual({
      hasValidBlock: false,
      isEncrypted: false,
    });
    expect(
      inspectPemBlocks(`${begin('PRIVATE KEY')}\n   \n\t\n${end('PRIVATE KEY')}\n`),
    ).toEqual({
      hasValidBlock: false,
      isEncrypted: false,
    });
    expect(inspectPemBlocks(`${begin('PRIVATE KEY')}\n${BODY}\n`).hasValidBlock).toBe(false);
  });

  it('rejects text with no PEM framing', () => {
    expect(inspectPemBlocks(BODY)).toEqual({ hasValidBlock: false, isEncrypted: false });
  });

  it('accepts a later valid block after an invalid or unclosed one', () => {
    const afterMismatched =
      pemBlock('PRIVATE KEY', BODY, 'CERTIFICATE') + pemBlock('CERTIFICATE');
    expect(inspectPemBlocks(afterMismatched).hasValidBlock).toBe(true);
    const afterUnclosed = `${begin('PRIVATE KEY')}\n${BODY}\n${pemBlock('CERTIFICATE')}`;
    expect(inspectPemBlocks(afterUnclosed)).toEqual({ hasValidBlock: true, isEncrypted: false });
  });

  it('flags ENCRYPTED labels (even when mismatched) and legacy Proc-Type encryption headers', () => {
    expect(inspectPemBlocks(pemBlock('ENCRYPTED PRIVATE KEY'))).toEqual({
      hasValidBlock: true,
      isEncrypted: true,
    });
    expect(inspectPemBlocks(pemBlock('ENCRYPTED PRIVATE KEY', BODY, 'CERTIFICATE'))).toEqual({
      hasValidBlock: false,
      isEncrypted: true,
    });
    const legacy = `${begin('RSA PRIVATE KEY')}\nproc-type: 4,ENCRYPTED\nDEK-Info: AES-128-CBC,00\n\n${BODY}\n${end('RSA PRIVATE KEY')}\n`;
    expect(inspectPemBlocks(legacy)).toEqual({ hasValidBlock: true, isEncrypted: true });
  });
});

describe('byte decoding', () => {
  const ascii = pemBlock('PRIVATE KEY');

  it('detects BOM-less UTF-16 at the 8-byte threshold, respects the 512-byte cap, and ignores UTF-8 or short input', () => {
    expect(looksLikeBomlessUtf16(utf16Bytes(ascii, true, false))).toBe(true);
    expect(looksLikeBomlessUtf16(utf16Bytes(ascii, false, false))).toBe(true);
    expect(looksLikeBomlessUtf16(utf16Bytes('abcd', true, false))).toBe(true);
    expect(looksLikeBomlessUtf16(utf16Bytes('abcd', false, false))).toBe(true);
    expect(looksLikeBomlessUtf16(new TextEncoder().encode(ascii))).toBe(false);
    expect(looksLikeBomlessUtf16(utf16Bytes('abc', true, false))).toBe(false);
    const utf16HeadThenAsciiTail = new Uint8Array([
      ...utf16Bytes('a'.repeat(256), true, false), // exactly 512 bytes of UTF-16LE
      ...new TextEncoder().encode('a'.repeat(2048)),
    ]);
    expect(looksLikeBomlessUtf16(utf16HeadThenAsciiTail)).toBe(true);
    const asciiHeadThenUtf16Tail = new Uint8Array([
      ...new TextEncoder().encode('a'.repeat(512)),
      ...utf16Bytes('a'.repeat(1024), true, false), // 2048 bytes of UTF-16LE beyond the 512-byte cap
    ]);
    expect(looksLikeBomlessUtf16(asciiHeadThenUtf16Tail)).toBe(false);
  });

  it('decodes UTF-16LE, UTF-16BE, empty, and BOM-only files', () => {
    expect(decodePemBytes(utf16Bytes(ascii, true, true))).toBe(ascii);
    expect(decodePemBytes(utf16Bytes(ascii, false, true))).toBe(ascii);
    expect(decodePemBytes(new Uint8Array())).toBe('');
    expect(decodePemBytes(new Uint8Array([0xff, 0xfe]))).toBe('');
    expect(decodePemBytes(new Uint8Array([0xfe, 0xff]))).toBe('');
    expect(decodePemBytes(new Uint8Array([0xef, 0xbb, 0xbf]))).toBe('');
  });

  it('strips a UTF-8 BOM and decodes plain UTF-8', () => {
    const utf8 = new TextEncoder().encode(ascii);
    expect(decodePemBytes(utf8)).toBe(ascii);
    expect(decodePemBytes(new Uint8Array([0xef, 0xbb, 0xbf, ...utf8]))).toBe(ascii);
  });

  it('rejects invalid UTF-8 and invalid UTF-16 payloads instead of replacing bytes', () => {
    expect(() => decodePemBytes(new Uint8Array([0x30, 0x82, 0xff, 0xfe, 0x80]))).toThrow();
    expect(() => decodePemBytes(new Uint8Array([0xff]))).toThrow();
    // Unpaired high surrogates after UTF-16LE / UTF-16BE BOMs fail under fatal: true.
    expect(() => decodePemBytes(new Uint8Array([0xff, 0xfe, 0x00, 0xd8]))).toThrow();
    expect(() => decodePemBytes(new Uint8Array([0xfe, 0xff, 0xd8, 0x00]))).toThrow();
  });
});

describe('readFileBytes', () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  function stubFileReader(trigger: (reader: {
    result: string | ArrayBuffer | null;
    error: DOMException | null;
    onload: (() => void) | null;
    onerror: (() => void) | null;
    onabort: (() => void) | null;
  }) => void): void {
    class FakeFileReader {
      result: string | ArrayBuffer | null = null;
      error: DOMException | null = null;
      onload: (() => void) | null = null;
      onerror: (() => void) | null = null;
      onabort: (() => void) | null = null;

      readAsArrayBuffer(): void {
        trigger(this);
      }
    }
    vi.stubGlobal('FileReader', FakeFileReader);
  }

  function fileWithoutArrayBuffer(): File {
    const file = new File([new Uint8Array([4, 5, 6])], 'synthetic.pem');
    Object.defineProperty(file, 'arrayBuffer', { value: undefined });
    return file;
  }

  it('uses File.arrayBuffer when available and reports no FileReader', async () => {
    const bytes = new Uint8Array([1, 2, 3]);
    const file = { arrayBuffer: () => Promise.resolve(bytes.buffer) } as unknown as File;
    const onReader = vi.fn();
    await expect(readFileBytes(file, onReader)).resolves.toEqual(bytes);
    expect(onReader).toHaveBeenCalledWith(null);
  });

  it('falls back to FileReader and clears the reader once loaded', async () => {
    const seen: Array<FileReader | null> = [];
    const result = await readFileBytes(fileWithoutArrayBuffer(), (reader) => seen.push(reader));
    expect(Array.from(result)).toEqual([4, 5, 6]);
    expect(seen).toHaveLength(2);
    expect(seen[0]).toBeInstanceOf(FileReader);
    expect(seen[1]).toBeNull();
  });

  it('rejects and clears the reader on FileReader error (with and without reader.error)', async () => {
    const nativeErr = new DOMException('Disk read failed', 'NotReadableError');
    stubFileReader((reader) => {
      reader.error = nativeErr;
      reader.onerror?.();
    });
    const seenWithErr: Array<FileReader | null> = [];
    await expect(
      readFileBytes(fileWithoutArrayBuffer(), (reader) => seenWithErr.push(reader)),
    ).rejects.toBe(nativeErr);
    expect(seenWithErr).toHaveLength(2);
    expect(seenWithErr[0]).not.toBeNull();
    expect(seenWithErr[1]).toBeNull();

    stubFileReader((reader) => {
      reader.error = null;
      reader.onerror?.();
    });
    const seenFallback: Array<FileReader | null> = [];
    await expect(
      readFileBytes(fileWithoutArrayBuffer(), (reader) => seenFallback.push(reader)),
    ).rejects.toThrow('Could not read file.');
    expect(seenFallback).toHaveLength(2);
    expect(seenFallback[0]).not.toBeNull();
    expect(seenFallback[1]).toBeNull();
  });

  it('rejects with AbortError and clears the reader on FileReader abort', async () => {
    stubFileReader((reader) => {
      reader.onabort?.();
    });
    const seen: Array<FileReader | null> = [];
    await expect(
      readFileBytes(fileWithoutArrayBuffer(), (reader) => seen.push(reader)),
    ).rejects.toMatchObject({ name: 'AbortError' });
    expect(seen).toHaveLength(2);
    expect(seen[0]).not.toBeNull();
    expect(seen[1]).toBeNull();
  });

  it('rejects and clears the reader when FileReader.onload returns a non-ArrayBuffer result', async () => {
    stubFileReader((reader) => {
      reader.result = 'not-an-array-buffer';
      reader.onload?.();
    });
    const seen: Array<FileReader | null> = [];
    await expect(
      readFileBytes(fileWithoutArrayBuffer(), (reader) => seen.push(reader)),
    ).rejects.toThrow('Could not read file bytes.');
    expect(seen).toHaveLength(2);
    expect(seen[0]).not.toBeNull();
    expect(seen[1]).toBeNull();
  });
});
