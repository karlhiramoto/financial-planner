/**
 * Client-side credential payload guards for the Connections tab keyring form.
 *
 * PEM text and `.pem`/`.key`/`.crt`/`.txt` files are validated here before
 * `app_store_credential` sends them to the OS keyring: size cap, strict
 * UTF-8/UTF-16 BOM decoding, BOM-less UTF-16 detection, control-character
 * rejection, BOM/CRLF normalization, and a linear BEGIN/END block inspector
 * that also flags encrypted keys. Nothing here touches the network or storage.
 */

export const MAX_SECRET_UTF8_BYTES = 256 * 1024;
export const DISALLOWED_CONTROL_RE = /[\u0000-\u0008\u000B\u000C\u000E-\u001F\u007F-\u009F]/;
const PEM_BEGIN_LINE_RE = /^-----BEGIN ([A-Z0-9][A-Z0-9 .-]*)-----$/;
const PEM_END_LINE_RE = /^-----END ([A-Z0-9][A-Z0-9 .-]*)-----$/;
const PEM_PROC_TYPE_ENCRYPTED_RE = /^Proc-Type:\s*4,\s*ENCRYPTED\b/i;

export function isPemCredentialField(field: string): boolean {
  return field.trim().toLowerCase().endsWith('_pem');
}

export function normalizePemText(raw: string): string {
  return raw.replace(/^\uFEFF/, '').replace(/\r\n?/g, '\n');
}

/** O(n) linear-time PEM block inspector (bounded anchored regexes) with encrypted-key detection. */
export function inspectPemBlocks(text: string): { hasValidBlock: boolean; isEncrypted: boolean } {
  const lines = text.split('\n');
  let openLabel: string | null = null;
  let bodyLines = 0;
  let hasValidBlock = false;
  let isEncrypted = false;

  for (const rawLine of lines) {
    const line = rawLine.trim();
    if (!line) continue;
    if (PEM_PROC_TYPE_ENCRYPTED_RE.test(line)) {
      isEncrypted = true;
    }
    const beginMatch = PEM_BEGIN_LINE_RE.exec(line);
    if (beginMatch) {
      openLabel = beginMatch[1];
      bodyLines = 0;
      if (openLabel.includes('ENCRYPTED')) {
        isEncrypted = true;
      }
      continue;
    }
    if (openLabel !== null) {
      const endMatch = PEM_END_LINE_RE.exec(line);
      if (endMatch) {
        if (endMatch[1] === openLabel && bodyLines > 0) {
          hasValidBlock = true;
        }
        openLabel = null;
        bodyLines = 0;
      } else {
        bodyLines += 1;
      }
    }
  }
  return { hasValidBlock, isEncrypted };
}

/** Heuristic for BOM-less UTF-16 ASCII text (alternating 0x00 and printable ASCII bytes). */
export function looksLikeBomlessUtf16(bytes: Uint8Array): boolean {
  if (bytes.length < 8) return false;
  const sampleLen = Math.min(bytes.length, 512) & ~1;
  const pairs = sampleLen / 2;
  if (pairs < 4) return false;
  let evenNull = 0;
  let oddNull = 0;
  let evenAscii = 0;
  let oddAscii = 0;
  for (let i = 0; i < sampleLen; i += 2) {
    const b0 = bytes[i];
    const b1 = bytes[i + 1];
    if (b0 === 0) evenNull += 1;
    if (b1 === 0) oddNull += 1;
    if ((b0 >= 0x20 && b0 <= 0x7e) || b0 === 0x09 || b0 === 0x0a || b0 === 0x0d) evenAscii += 1;
    if ((b1 >= 0x20 && b1 <= 0x7e) || b1 === 0x09 || b1 === 0x0a || b1 === 0x0d) oddAscii += 1;
  }
  const leLike = oddNull / pairs >= 0.7 && evenAscii / pairs >= 0.7;
  const beLike = evenNull / pairs >= 0.7 && oddAscii / pairs >= 0.7;
  return leLike || beLike;
}

export function readFileBytes(
  file: File,
  onReaderCreated?: (reader: FileReader | null) => void,
): Promise<Uint8Array> {
  if (typeof file.arrayBuffer === 'function') {
    onReaderCreated?.(null);
    return file.arrayBuffer().then((buf) => new Uint8Array(buf));
  }
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    onReaderCreated?.(reader);
    reader.onload = () => {
      onReaderCreated?.(null);
      if (reader.result instanceof ArrayBuffer) {
        resolve(new Uint8Array(reader.result));
      } else {
        reject(new Error('Could not read file bytes.'));
      }
    };
    reader.onerror = () => {
      onReaderCreated?.(null);
      reject(reader.error ?? new Error('Could not read file.'));
    };
    reader.onabort = () => {
      onReaderCreated?.(null);
      reject(new DOMException('File read aborted.', 'AbortError'));
    };
    reader.readAsArrayBuffer(file);
  });
}

export function decodePemBytes(bytes: Uint8Array): string {
  // Handle UTF-16LE/BE BOMs (e.g. PowerShell Out-File defaults on Windows) and UTF-8 strictly.
  if (bytes.length >= 2 && bytes[0] === 0xff && bytes[1] === 0xfe) {
    return new TextDecoder('utf-16le', { fatal: true }).decode(bytes.subarray(2));
  }
  if (bytes.length >= 2 && bytes[0] === 0xfe && bytes[1] === 0xff) {
    return new TextDecoder('utf-16be', { fatal: true }).decode(bytes.subarray(2));
  }
  const utf8Bytes =
    bytes.length >= 3 && bytes[0] === 0xef && bytes[1] === 0xbb && bytes[2] === 0xbf
      ? bytes.subarray(3)
      : bytes;
  return new TextDecoder('utf-8', { fatal: true }).decode(utf8Bytes);
}
