/**
 * State and handlers for the Connections tab's "Store API Token in OS Keyring" form, moved verbatim
 * from ConnectionsTab: slug, field (known or custom), secret value or PEM text/file, and the save.
 * Secrets go straight from this form to the app-only `app_store_credential` tool, never via the LLM.
 * ConnectionsTab still re-masks the secret on data-mode switches and calls `handlePreFillKeyring` /
 * `prefillCredentialFromChecklist` from the linking guide and the credential checklist.
 */
import React, { useEffect, useRef, useState, type RefObject } from 'react';
import { errMsg, formatBytes } from '../../lib/format';
import {
  DISALLOWED_CONTROL_RE,
  MAX_SECRET_UTF8_BYTES,
  decodePemBytes,
  inspectPemBlocks,
  isPemCredentialField,
  looksLikeBomlessUtf16,
  normalizePemText,
  readFileBytes,
} from '../../lib/pem';
import type { CredentialChecklistItem, HostBridge } from '../../types';
import {
  type KeyringShortcut,
  RESERVED_SHARED_SLUGS,
  normalizeInstitutionSlugPreview,
  resolveKeyringShortcutSlug,
} from '../institutionGuides';
import type { ConnectionsFeedback } from './types';

export const CUSTOM_FIELD_OPTION = '__custom__';

export const CREDENTIAL_FIELD_OPTIONS: ReadonlyArray<{ value: string; label: string }> = [
  { value: 'token', label: 'token (API / Flex Token)' },
  { value: 'private_key_pem', label: 'private_key_pem (Enable Banking RSA PEM)' },
  { value: 'app_id', label: 'app_id (Enable Banking App ID)' },
  { value: 'redirect_url', label: 'redirect_url (Enable Banking Redirect URL)' },
  { value: 'session_id', label: 'session_id (Enable Banking Session ID)' },
  { value: 'client_id', label: 'client_id (Plaid / OAuth Client ID)' },
  { value: 'secret', label: 'secret (Plaid API Secret)' },
  { value: 'sandbox_secret', label: 'sandbox_secret (Plaid Sandbox Secret)' },
  { value: 'access_token', label: 'access_token (Plaid / Legacy Teller Access Token)' },
  { value: 'access_url', label: 'access_url (SimpleFIN Access URL)' },
  { value: 'setup_token', label: 'setup_token (SimpleFIN Setup Token)' },
  { value: 'client_secret', label: 'client_secret (Schwab Client Secret)' },
  { value: 'oauth_token_json', label: 'oauth_token_json (OAuth Token JSON)' },
  { value: 'token_json', label: 'token_json (Drive OAuth JSON)' },
  { value: 'cert_pem', label: 'cert_pem (Legacy Teller — Discontinued)' },
  { value: 'key_pem', label: 'key_pem (Legacy Teller — Discontinued)' },
];

export interface UseCredentialFormOptions {
  bridge: HostBridge;
  mountedRef: RefObject<boolean>;
  /** ConnectionsTab's top-level feedback banner, cleared when a save starts. */
  setFeedback: (feedback: ConnectionsFeedback | null) => void;
  onRefresh: () => Promise<void>;
  /** The Add/Edit Institution form's slug and edit target, used to resolve guide shortcuts. */
  instId: string;
  editingInstId: string | null;
}

export function useCredentialForm({
  bridge,
  mountedRef,
  setFeedback,
  onRefresh,
  instId,
  editingInstId,
}: UseCredentialFormOptions) {
  // OS Keyring secret form state (goes directly via app-only tool, never via LLM)
  const [credInst, setCredInst] = useState('');
  const [credFieldMode, setCredFieldMode] = useState('token');
  const [customFieldDraft, setCustomFieldDraft] = useState('');
  const [committedCustomField, setCommittedCustomField] = useState('');
  const [credValue, setCredValue] = useState('');
  const [showCredSecret, setShowCredSecret] = useState(false);
  const [previousPemValue, setPreviousPemValue] = useState<string | null>(null);
  const [pemFileMeta, setPemFileMeta] = useState<{ name: string; bytes: number } | null>(null);
  const [readingPemFile, setReadingPemFile] = useState(false);
  const [savingCredential, setSavingCredential] = useState(false);
  const [credFeedback, setCredFeedback] = useState<ConnectionsFeedback | null>(null);
  const pemFileInputRef = useRef<HTMLInputElement | null>(null);
  const credInstInputRef = useRef<HTMLInputElement | null>(null);
  const credValueInputRef = useRef<HTMLInputElement | null>(null);
  const credPemTextareaRef = useRef<HTMLTextAreaElement | null>(null);
  const [credFocusRequest, setCredFocusRequest] = useState<{
    target: 'slug' | 'secret' | 'pem';
    seq: number;
  } | null>(null);
  const activeReaderRef = useRef<FileReader | null>(null);
  const pemReadSeqRef = useRef(0);

  useEffect(() => {
    if (!credFocusRequest) return;
    if (credFocusRequest.target === 'slug') {
      credInstInputRef.current?.focus();
    } else if (credFocusRequest.target === 'pem') {
      credPemTextareaRef.current?.focus();
    } else {
      credValueInputRef.current?.focus();
    }
  }, [credFocusRequest]);

  useEffect(() => {
    return () => {
      pemReadSeqRef.current += 1;
      activeReaderRef.current?.abort();
      activeReaderRef.current = null;
    };
  }, []);

  const effectiveCommittedField = credFieldMode === CUSTOM_FIELD_OPTION ? committedCustomField : credFieldMode;
  const isPemField = isPemCredentialField(effectiveCommittedField);

  const cancelInFlightPemRead = () => {
    pemReadSeqRef.current += 1;
    activeReaderRef.current?.abort();
    activeReaderRef.current = null;
    setReadingPemFile(false);
  };

  const applyFieldTransition = (clearValue: boolean) => {
    cancelInFlightPemRead();
    setShowCredSecret(false);
    setPemFileMeta(null);
    setPreviousPemValue(null);
    setCredFeedback(null);
    if (pemFileInputRef.current) {
      pemFileInputRef.current.value = '';
    }
    if (clearValue) {
      setCredValue('');
    }
  };

  const handleCredFieldSelectChange = (nextMode: string) => {
    if (savingCredential || nextMode === credFieldMode) return;
    setCredFieldMode(nextMode);
    // Switching credential fields clears the secret value to prevent cross-field accidents
    // (e.g. revealing a password token in plaintext textarea or saving cert_pem as key_pem).
    applyFieldTransition(true);
  };

  const commitCustomField = () => {
    if (savingCredential || credFieldMode !== CUSTOM_FIELD_OPTION) return;
    const trimmed = customFieldDraft.trim();
    if (trimmed === committedCustomField) return;
    const wasPem = isPemCredentialField(committedCustomField);
    const nextIsPem = isPemCredentialField(trimmed);
    setCommittedCustomField(trimmed);
    setShowCredSecret(false);
    if (wasPem !== nextIsPem || pemFileMeta !== null) {
      applyFieldTransition(true);
    }
  };

  const handlePreFillKeyring = (shortcut: KeyringShortcut) => {
    if (savingCredential) return;
    const targetSlug = resolveKeyringShortcutSlug(shortcut, instId, editingInstId !== null);
    const isKnownOption = CREDENTIAL_FIELD_OPTIONS.some((opt) => opt.value === shortcut.field);
    const prevSlug = credInst.trim();
    const prevIsReservedForInstShortcut =
      shortcut.slugMode === 'institution' &&
      editingInstId === null &&
      !targetSlug &&
      Boolean(prevSlug) &&
      RESERVED_SHARED_SLUGS.has(normalizeInstitutionSlugPreview(prevSlug));
    const prevField =
      credFieldMode === CUSTOM_FIELD_OPTION
        ? customFieldDraft.trim() || committedCustomField.trim()
        : credFieldMode.trim();
    const slugChanged =
      prevIsReservedForInstShortcut || (Boolean(targetSlug) && targetSlug !== prevSlug);
    const modeChanged = credFieldMode === CUSTOM_FIELD_OPTION && isKnownOption;
    const customCommittedMismatch =
      credFieldMode === CUSTOM_FIELD_OPTION && shortcut.field !== committedCustomField.trim();
    const fieldChanged = shortcut.field !== prevField || modeChanged || customCommittedMismatch;

    if (targetSlug) {
      setCredInst(targetSlug);
    } else if (prevIsReservedForInstShortcut) {
      setCredInst('');
    }
    const effectiveSlug = targetSlug || (prevIsReservedForInstShortcut ? '' : prevSlug);

    if (isKnownOption) {
      setCredFieldMode(shortcut.field);
      setCustomFieldDraft('');
      setCommittedCustomField('');
    } else {
      setCredFieldMode(CUSTOM_FIELD_OPTION);
      setCustomFieldDraft(shortcut.field);
      setCommittedCustomField(shortcut.field);
    }

    if (slugChanged || fieldChanged) {
      applyFieldTransition(true);
    }

    const hintText = effectiveSlug
      ? `Pre-filled OS Keyring for '${effectiveSlug}' (${shortcut.field}). Enter or select the secret value and click Save to Keyring.`
      : `Pre-filled field '${shortcut.field}'. Enter your institution slug (matching Add Institution) and secret value, then click Save to Keyring.`;
    if (slugChanged || fieldChanged || (!credValue.trim() && !credFeedback)) {
      setCredFeedback({ kind: 'status', text: hintText });
    }

    const focusTarget: 'slug' | 'secret' | 'pem' = !effectiveSlug
      ? 'slug'
      : isPemCredentialField(shortcut.field)
        ? 'pem'
        : 'secret';
    setCredFocusRequest((prev) => ({ target: focusTarget, seq: (prev?.seq ?? 0) + 1 }));
  };

  /** The OS Keyring half of a credential checklist `prefill_keyring` action. */
  const prefillCredentialFromChecklist = (item: CredentialChecklistItem) => {
    if (savingCredential) return;
    const isKnownOption = CREDENTIAL_FIELD_OPTIONS.some((opt) => opt.value === item.field);
    setCredInst(item.secret_id);
    if (isKnownOption) {
      setCredFieldMode(item.field);
      setCustomFieldDraft('');
      setCommittedCustomField('');
    } else {
      setCredFieldMode(CUSTOM_FIELD_OPTION);
      setCustomFieldDraft(item.field);
      setCommittedCustomField(item.field);
    }
    applyFieldTransition(true);
    setCredFeedback({
      kind: 'status',
      text: `Pre-filled OS Keyring for '${item.secret_id}' (${item.field}). Enter or select the value and click Save to Keyring.`,
    });
    const focusTarget: 'secret' | 'pem' = isPemCredentialField(item.field) ? 'pem' : 'secret';
    setCredFocusRequest((prev) => ({ target: focusTarget, seq: (prev?.seq ?? 0) + 1 }));
  };

  const handlePemFileChange = async (e: React.ChangeEvent<HTMLInputElement>) => {
    const file = e.target.files?.[0];
    // Reset input immediately so re-selecting the same file still fires onChange.
    e.target.value = '';
    if (!file || savingCredential) return;

    if (file.size === 0) {
      setCredFeedback({ kind: 'error', text: `Selected file '${file.name}' is empty.` });
      return;
    }
    if (file.size > MAX_SECRET_UTF8_BYTES) {
      setCredFeedback({
        kind: 'error',
        text: `Selected file '${file.name}' exceeds the 256 KB limit for PEM credentials.`,
      });
      return;
    }

    cancelInFlightPemRead();
    const seq = ++pemReadSeqRef.current;
    setReadingPemFile(true);
    setCredFeedback(null);
    try {
      const bytes = await readFileBytes(file, (reader) => {
        if (pemReadSeqRef.current === seq) {
          activeReaderRef.current = reader;
        }
      });
      if (!mountedRef.current || pemReadSeqRef.current !== seq) return;

      const hasUtf16Bom =
        bytes.length >= 2 &&
        ((bytes[0] === 0xff && bytes[1] === 0xfe) || (bytes[0] === 0xfe && bytes[1] === 0xff));
      if (!hasUtf16Bom && looksLikeBomlessUtf16(bytes)) {
        setCredFeedback({
          kind: 'error',
          text: `Selected file '${file.name}' appears to be UTF-16 without a BOM. Re-save it as UTF-8 (or UTF-16 with BOM) and try again.`,
        });
        return;
      }

      let decodedText: string;
      try {
        decodedText = decodePemBytes(bytes);
      } catch {
        setCredFeedback({
          kind: 'error',
          text: `Selected file '${file.name}' appears to be binary or invalid text (not a UTF-8/UTF-16 PEM file). If this is a DER-encoded certificate, convert it first (openssl x509 -inform der -in cert.cer -out cert.pem).`,
        });
        return;
      }

      if (DISALLOWED_CONTROL_RE.test(decodedText)) {
        setCredFeedback({
          kind: 'error',
          text: `Selected file '${file.name}' appears to be binary (not a text PEM file). If this is a DER-encoded certificate, convert it first (openssl x509 -inform der -in cert.cer -out cert.pem).`,
        });
        return;
      }

      const normalized = normalizePemText(decodedText);
      if (!normalized.trim()) {
        setCredFeedback({
          kind: 'error',
          text: `Selected file '${file.name}' contains only whitespace.`,
        });
        return;
      }

      const replacedPrior = credValue.trim().length > 0 ? credValue : null;
      setPreviousPemValue(replacedPrior);
      setCredValue(normalized);
      setPemFileMeta({ name: file.name, bytes: file.size });

      const { hasValidBlock, isEncrypted } = inspectPemBlocks(normalized);
      if (isEncrypted) {
        setCredFeedback({
          kind: 'warn',
          text: `Loaded '${file.name}', but it appears to be an encrypted PEM key. Financial Planner does not prompt for key passphrases — decrypt it first (e.g. openssl pkey -in key.pem -out key-decrypted.pem) before saving.`,
        });
      } else if (!hasValidBlock) {
        setCredFeedback({
          kind: 'warn',
          text: `Loaded '${file.name}', but it does not contain matching -----BEGIN ...----- / -----END ...----- PEM markers. Verify the contents before saving.`,
        });
      } else {
        setCredFeedback({
          kind: 'status',
          text: replacedPrior
            ? `Replaced previous PEM text with '${file.name}' (${formatBytes(file.size)}) locally. Click Save to Keyring to store it, or Undo to restore.`
            : `Loaded '${file.name}' (${formatBytes(file.size)}) locally. Click Save to Keyring to store it securely.`,
        });
      }
    } catch (err) {
      if (!mountedRef.current || pemReadSeqRef.current !== seq) return;
      if (err instanceof DOMException && err.name === 'AbortError') return;
      setCredFeedback({
        kind: 'error',
        text: `Could not read PEM file '${file.name}': ${errMsg(err)}`,
      });
    } finally {
      if (mountedRef.current && pemReadSeqRef.current === seq) {
        setReadingPemFile(false);
      }
    }
  };

  const handlePemTextChange = (e: React.ChangeEvent<HTMLTextAreaElement>) => {
    if (savingCredential) return;
    cancelInFlightPemRead();
    const nextVal = e.target.value;
    setCredValue(nextVal);
    if (pemFileMeta) setPemFileMeta(null);
    if (previousPemValue !== null) setPreviousPemValue(null);

    if (!nextVal.trim()) {
      setCredFeedback(null);
      return;
    }
    if (DISALLOWED_CONTROL_RE.test(nextVal)) {
      setCredFeedback({
        kind: 'error',
        text: 'Pasted PEM contains binary or disallowed control characters.',
      });
      return;
    }
    const { hasValidBlock, isEncrypted } = inspectPemBlocks(normalizePemText(nextVal));
    if (isEncrypted) {
      setCredFeedback({
        kind: 'warn',
        text: 'Encrypted PEM key detected. Financial Planner does not prompt for key passphrases — decrypt it first (e.g. openssl pkey -in key.pem -out key-decrypted.pem) before saving.',
      });
    } else if (!hasValidBlock) {
      setCredFeedback({
        kind: 'warn',
        text: 'Pasted text does not contain matching -----BEGIN ...----- / -----END ...----- PEM markers. Verify the contents before saving.',
      });
    } else {
      setCredFeedback(null);
    }
  };

  const handleClearPem = () => {
    if (savingCredential) return;
    cancelInFlightPemRead();
    setCredValue('');
    setPemFileMeta(null);
    setPreviousPemValue(null);
    setCredFeedback(null);
    if (pemFileInputRef.current) {
      pemFileInputRef.current.value = '';
    }
  };

  const handleUndoPemReplace = () => {
    if (savingCredential || previousPemValue === null) return;
    cancelInFlightPemRead();
    const restored = previousPemValue;
    setCredValue(restored);
    setPemFileMeta(null);
    setPreviousPemValue(null);
    setCredFeedback({ kind: 'status', text: 'Restored previous PEM text.' });
  };

  const handleStoreCredential = async (e: React.FormEvent) => {
    e.preventDefault();
    if (readingPemFile || savingCredential) return;
    const trimmedInst = credInst.trim();
    const trimmedField =
      credFieldMode === CUSTOM_FIELD_OPTION ? customFieldDraft.trim() : credFieldMode.trim();
    if (credFieldMode === CUSTOM_FIELD_OPTION && trimmedField !== committedCustomField) {
      setCommittedCustomField(trimmedField);
    }
    const targetIsPem = isPemCredentialField(trimmedField);
    const rawCandidate = targetIsPem ? normalizePemText(credValue).trim() : credValue.trim();

    if (!trimmedInst || !trimmedField || !rawCandidate) {
      setCredFeedback({
        kind: 'error',
        text: 'Institution slug, field name, and a non-empty secret value are all required.',
      });
      return;
    }
    if (targetIsPem && DISALLOWED_CONTROL_RE.test(rawCandidate)) {
      setCredFeedback({
        kind: 'error',
        text: 'PEM secret contains binary or disallowed control characters.',
      });
      return;
    }
    if (new TextEncoder().encode(rawCandidate).length > MAX_SECRET_UTF8_BYTES) {
      setCredFeedback({
        kind: 'error',
        text: 'Secret value exceeds the 256 KB maximum supported size.',
      });
      return;
    }

    cancelInFlightPemRead();
    setSavingCredential(true);
    setFeedback(null);
    setCredFeedback(null);
    let stored = false;
    try {
      await bridge.callServerTool('app_store_credential', {
        connector_id: trimmedInst,
        field: trimmedField,
        value: rawCandidate,
      });
      stored = true;
      if (!mountedRef.current) return;
      setCredValue('');
      setShowCredSecret(false);
      setPemFileMeta(null);
      setPreviousPemValue(null);
      if (pemFileInputRef.current) {
        pemFileInputRef.current.value = '';
      }
      setCredFeedback({
        kind: 'status',
        text: `Credential saved securely to OS Keyring for '${trimmedInst}' (${trimmedField}) — never sent to chat or git.`,
      });
    } catch (err) {
      if (!mountedRef.current) return;
      setCredFeedback({ kind: 'error', text: `Could not store credential: ${errMsg(err)}` });
    }

    if (stored) {
      // App.tsx's onRefresh (fetchTabState) handles refresh errors in its own top-level alert banner.
      try {
        await onRefresh();
      } finally {
        if (mountedRef.current) {
          setSavingCredential(false);
        }
      }
      return;
    }

    if (mountedRef.current) {
      setSavingCredential(false);
    }
  };

  return {
    credInst,
    setCredInst,
    credFieldMode,
    customFieldDraft,
    setCustomFieldDraft,
    credValue,
    setCredValue,
    showCredSecret,
    setShowCredSecret,
    previousPemValue,
    pemFileMeta,
    readingPemFile,
    savingCredential,
    credFeedback,
    setCredFeedback,
    pemFileInputRef,
    credInstInputRef,
    credValueInputRef,
    credPemTextareaRef,
    isPemField,
    handleCredFieldSelectChange,
    commitCustomField,
    handlePreFillKeyring,
    prefillCredentialFromChecklist,
    handlePemFileChange,
    handlePemTextChange,
    handleClearPem,
    handleUndoPemReplace,
    handleStoreCredential,
  };
}

export type CredentialFormState = ReturnType<typeof useCredentialForm>;
