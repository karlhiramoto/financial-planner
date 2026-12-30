"""Linked Google Drive & Local Statement Ingestion Pipeline (strictly read-only).

Supports:
1. Primary Antigravity Mode: `gdrive readonly` CLI downloads files into
   `${PLUGIN_DATA}/imports/gdrive/` and invokes `ingest_documents(...)` with
   Drive metadata (`file_id`, `modified_time`, `source_url`).
2. Optional Standalone Mode: Direct Google Drive API v3 (`drive.readonly` scope)
   using an OAuth token stored in OS Keyring.
3. Strict path confinement to `${PLUGIN_DATA}/imports/`, atomic per-document
   SQLite transactions, deduplication by `(source_type, external_id, modified_time)`
   and `file_hash_sha256`, plus a `needs_review` queue for unrecognized PDFs.
"""

from __future__ import annotations

import json
import math
import os
import re
import stat
from datetime import date
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx

from ..db.enums import DEFAULT_TAX_BUCKET_BY_TYPE, AccountType, TaxBucket
from ..db.repository import (
    ALLOWED_PROPERTY_LEDGER_ENTRY_TYPES,
    LedgerRepository,
    normalize_loan_suffix,
    parse_iso_utc,
    utc_now_iso,
)
from ..profile import GDriveFolderConfig
from ..secrets import SecretStore
from ..util.text import CARD_NUMBER_RE as _CARD_NUMBER_RE
from ..util.text import EIN_RE as _EIN_RE
from ..util.text import EMAIL_RE as _EMAIL_RE
from ..util.text import ES_DNI_NIE_RE as _ES_DNI_NIE_RE
from ..util.text import PII_LONG_DIGITS_RE as _LONG_DIGIT_RE
from ..util.text import SSN_LABELED_SPACED_RE as _SSN_LABELED_SPACED_RE
from ..util.text import SSN_RE as _SSN_RE
from ..util.text import sha256_file
from .base import redact_secrets
from .market_data import normalize_ticker_for_yahoo
from .statement_parsers import _common as _statement_parsers_common
from .statement_parsers.registry import dispatch_statement_parser

MAX_PREVIEW_CHARS = 3000
MAX_PDF_BYTES = 25 * 1024 * 1024
MAX_NEEDS_REVIEW_ITEMS = 100
MAX_TOTAL_PREVIEW_CHARS = 120_000
MAX_COMMIT_BATCH_ITEMS = 500
MAX_MONETARY_VALUE = 1e12
GDRIVE_FILES_API = "https://www.googleapis.com/drive/v3/files"
TEXT_PREVIEW_EXTENSIONS = {".txt", ".csv", ".tsv", ".json", ".xml", ".ofx", ".qfx", ".md"}
ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}(?:T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z)?$")
STRICT_ISO_DAY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
STRICT_MONTH_RE = re.compile(r"^(?:19|20)\d{2}-(?:0[1-9]|1[0-2])$")
ISO_CURRENCY_RE = re.compile(r"^[A-Z]{3}$")
GDRIVE_EXTERNAL_ID_RE = re.compile(r"^[A-Za-z0-9_-]{4,128}$")
_IBAN_RE = re.compile(r"\b[A-Z]{2}\d{2}(?:[ \t\-]?[A-Z0-9]{2,4}){3,8}\b")
_LABELED_ACCT_RE = re.compile(
    r"(?i)\b((?:loan|account|acct|mortgage|routing|iban|card|ssn|tin|dni|nie|nif|tax[ \t]+id)"
    r"(?:[ \t]{1,8}(?:number|no\.?|#|id)(?:[ \t]{0,8}[:\-][ \t]{0,8}|[ \t]{1,8})"
    r"|[ \t]{0,8}[:\-][ \t]{0,8}"
    r"|[ \t]{1,8}(?=[*•xX0-9]{2,}[0-9])))"
    r"([A-Za-z0-9*•.\-]{2,24}(?:[ \t][0-9]{2,6}){0,6})"
)
_EXPLICIT_ID_PREFIX_RE = re.compile(r"(?i)\b(?:number|no\.?|#|id|routing|iban|ssn|tin|dni|nie|nif|tax[ \t]+id)\b")
_OS_HOME_PATH_RE = re.compile(r"(?:[A-Za-z]:[/\\]{1,2}Users[/\\]{1,2}|/Users/|/home/)[A-Za-z0-9._-]+", re.IGNORECASE)
_MAX_PRE_REDACT_ERROR_CHARS = 32_768
_MAX_SANITIZED_ERROR_CHARS = 2000


def _passes_luhn(digits: str) -> bool:
    """Return True when an all-digit ASCII card candidate has a valid payment-card IIN prefix and Luhn checksum."""
    if not (digits.isascii() and digits.isdigit()):
        return False
    if len(digits) == 15:
        if digits[:2] not in {"34", "37"}:
            return False
    elif len(digits) == 16:
        lead = digits[0]
        if lead == "2":
            if not (2200 <= int(digits[:4]) <= 2720):
                return False
        elif lead == "3":
            if not (3528 <= int(digits[:4]) <= 3589 or digits[:2] in {"36", "38", "39"}):
                return False
        elif lead not in "456":
            return False
    else:
        return False
    total = 0
    parity = len(digits) % 2
    for idx, ch in enumerate(digits):
        d = ord(ch) - 48
        if idx % 2 == parity:
            d *= 2
            if d > 9:
                d -= 9
        total += d
    return total % 10 == 0


def _validate_source_url(raw_url: Any) -> str | None:
    """Validate that an optional provenance URL is a clean http/https URL without credentials or control chars."""
    if raw_url is None:
        return None
    if not isinstance(raw_url, str):
        raise ValueError("source_url must be a string.")
    cleaned = raw_url.strip()
    if not cleaned:
        return None
    if len(cleaned) > 2048 or any(ord(ch) < 32 or ord(ch) == 127 or ch.isspace() for ch in cleaned):
        raise ValueError("Invalid source_url: contains control characters, whitespace, or exceeds 2048 characters.")
    parsed = urlsplit(cleaned)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
        raise ValueError("Invalid source_url: only http:// and https:// URLs with a hostname are allowed.")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("Invalid source_url: embedded credentials are not allowed.")
    return cleaned


def _redact_sensitive_preview(text: str) -> str:
    """Redact SSNs, TINs, DNI/NIE, emails, IBANs, payment cards, and long loan/account numbers from preview text."""
    if not text:
        return ""
    out = _SSN_RE.sub("[REDACTED-SSN]", text)
    out = _SSN_LABELED_SPACED_RE.sub(r"\1[REDACTED-SSN]", out)
    out = _EIN_RE.sub("[REDACTED-TIN]", out)
    out = _ES_DNI_NIE_RE.sub("[REDACTED-ID]", out)
    out = _EMAIL_RE.sub("[REDACTED-EMAIL]", out)

    def _mask_iban(match: re.Match[str]) -> str:
        compact = re.sub(r"[^A-Z0-9]", "", match.group(0))
        if len(compact) >= 14 and sum(ch.isdigit() for ch in compact) >= 4:
            return "[REDACTED-IBAN]"
        return match.group(0)

    def _mask_card(match: re.Match[str]) -> str:
        raw_match = match.group(0)
        groups = re.split(r"[- \t]+", raw_match)
        if len(groups) == 4 and all(len(g) == 4 and 1900 <= int(g) <= 2099 for g in groups):
            return raw_match
        digits = "".join(groups)
        if not _passes_luhn(digits):
            return raw_match
        return f"****{digits[-4:]}"

    out = _IBAN_RE.sub(_mask_iban, out)
    out = _CARD_NUMBER_RE.sub(_mask_card, out)

    def _mask_labeled(match: re.Match[str]) -> str:
        prefix, val = match.group(1), match.group(2)
        if val.startswith("[REDACTED"):
            return match.group(0)
        digits = re.sub(r"\D", "", val)
        if len(digits) >= 4:
            return f"{prefix}****{digits[-4:]}"
        if len(digits) >= 1 or any(ch in val for ch in "*•"):
            return f"{prefix}[REDACTED]"
        if _EXPLICIT_ID_PREFIX_RE.search(prefix):
            return f"{prefix}[REDACTED]"
        return match.group(0)

    out = _LABELED_ACCT_RE.sub(_mask_labeled, out)
    out = _LONG_DIGIT_RE.sub(lambda m: f"****{m.group(0)[-4:]}", out)
    return out


def _sanitize_ingestion_error(exc: Exception) -> str:
    """Redact secrets, PII, and OS filesystem paths from ingestion/preview error messages."""
    if isinstance(exc, OSError):
        raw = f"{type(exc).__name__}: {exc.strerror or type(exc).__name__}"
    else:
        raw = f"{type(exc).__name__}: {exc}"
    # Redact on a generous window BEFORE truncating to final display length so a secret
    # spanning the 2000-char boundary never loses its closing quote and leaks unredacted.
    pre_bounded = raw[:_MAX_PRE_REDACT_ERROR_CHARS]
    scrubbed = redact_secrets(pre_bounded) or pre_bounded
    scrubbed = _OS_HOME_PATH_RE.sub("[REDACTED-PATH]", scrubbed)
    scrubbed = _redact_sensitive_preview(scrubbed)
    return scrubbed[:_MAX_SANITIZED_ERROR_CHARS]


def _format_byte_limit(limit_bytes: int) -> str:
    """Format a byte cap concisely without producing 7+ digit runs that PII redaction would mask."""
    mib = 1024 * 1024
    kib = 1024
    if limit_bytes >= mib:
        if limit_bytes % mib == 0:
            return f"{limit_bytes // mib} MiB"
        return f"{limit_bytes / mib:.1f} MiB"
    if limit_bytes >= kib:
        if limit_bytes % kib == 0:
            return f"{limit_bytes // kib} KiB"
        return f"{limit_bytes / kib:.1f} KiB"
    return f"{limit_bytes} bytes"


def _oversized_text_preview_notice(limit_bytes: int) -> str:
    return (
        f"[Text statement skipped: file exceeds {_format_byte_limit(limit_bytes)} limit; "
        "split export into smaller date ranges]"
    )


def _read_bounded_text_preview(path: Path, max_chars: int = MAX_PREVIEW_CHARS) -> str:
    """Read a bounded prefix of a text/CSV statement without loading huge files into RAM, redacting PII."""
    limit = _statement_parsers_common.MAX_TEXT_STATEMENT_BYTES
    if isinstance(limit, bool) or limit < 0:
        return "[Text statement skipped: invalid size limit]"
    try:
        st = path.stat()
        if not stat.S_ISREG(st.st_mode):
            return "[Text statement skipped: not a regular file]"
        if st.st_size > limit:
            return _oversized_text_preview_notice(limit)
        with path.open("rb") as fh:
            fd_st = os.fstat(fh.fileno())
            if not stat.S_ISREG(fd_st.st_mode):
                return "[Text statement skipped: not a regular file]"
            if fd_st.st_size > limit:
                return _oversized_text_preview_notice(limit)
            target_chars = max(0, max_chars)
            if target_chars == 0:
                return ""
            # Read a generous bounded window and trim any mid-stream cut back to a complete line
            # (or token delimiter) BEFORE redaction so shrinkage can never expose a half-sliced token.
            max_read_bytes = min(max(target_chars * 8, 65_536), limit)
            raw_bytes = fh.read(max_read_bytes + 1)
        if len(raw_bytes) > limit:
            return _oversized_text_preview_notice(limit)
        reached_eof = len(raw_bytes) <= max_read_bytes
        if not reached_eof:
            raw_bytes = raw_bytes[:max_read_bytes]
        decoded = raw_bytes.decode("utf-8", errors="replace")
        if not reached_eof:
            last_nl = max(decoded.rfind("\n"), decoded.rfind("\r"))
            if last_nl >= 0:
                decoded = decoded[: last_nl + 1]
            else:
                # Single-line file truncated mid-stream: prefer trimming at a non-space field delimiter
                # so multi-space PII tokens (cards, IBANs, spaced SSNs) are never split mid-field.
                m_field = re.search(r"[,;:|][^,;:|]*$", decoded)
                if m_field is not None:
                    decoded = decoded[: m_field.start() + 1]
                else:
                    redacted = _redact_sensitive_preview(decoded)
                    return (redacted[:-128] if len(redacted) > 128 else "")[:target_chars]
        return _redact_sensitive_preview(decoded)[:target_chars]
    except OSError as exc:
        return f"[Text preview unavailable: {_sanitize_ingestion_error(exc)}]"


def resolve_confined_path(raw_path: str | Path, allowed_root: Path) -> Path:
    """Resolve `raw_path` and reject any path (or symlink) escaping `allowed_root`."""
    root = allowed_root.resolve()
    candidate = Path(raw_path).resolve()
    try:
        candidate.relative_to(root)
    except ValueError as exc:
        raise ValueError(
            f"Access denied: path '{raw_path}' must reside inside the configured imports directory '{root}'."
        ) from exc
    return candidate


def extract_pdf_preview(path: Path, max_chars: int = MAX_PREVIEW_CHARS) -> str:
    """Extract text preview from a PDF safely via pdfplumber with strict file-size and PII redaction guards."""
    target_chars = max(0, max_chars)
    if target_chars == 0:
        return ""
    try:
        st = path.stat()
        if not stat.S_ISREG(st.st_mode):
            return "[PDF preview skipped: not a regular file]"
        if st.st_size > MAX_PDF_BYTES:
            return "[PDF preview skipped: file exceeds 25 MiB limit]"
    except OSError as exc:
        return f"[PDF text extraction unavailable: {_sanitize_ingestion_error(exc)}]"
    try:
        import pdfplumber  # noqa: PLC0415

        chunks: list[str] = []
        total = 0
        with pdfplumber.open(str(path)) as pdf:
            for page in pdf.pages[:5]:
                txt = page.extract_text() or ""
                if txt:
                    chunks.append(txt)
                    total += len(txt)
                    if total >= target_chars:
                        break
        return _redact_sensitive_preview("\n\n".join(chunks))[:target_chars]
    except Exception as exc:  # noqa: BLE001
        return f"[PDF text extraction unavailable: {_sanitize_ingestion_error(exc)}]"


def _infer_portal_from_path(
    repo: LedgerRepository,
    local_path: Path,
    explicit_portal_id: str | None,
    *,
    conn: Any,
) -> dict[str, Any] | None:
    """Resolve a configured `property_portals` row from an explicit `portal_id` or parent folder slug."""
    if explicit_portal_id:
        found = repo.get_property_portal(str(explicit_portal_id).strip(), conn=conn)
        if found is not None:
            return found
    for ancestor in (local_path.parent, local_path.parent.parent):
        slug = ancestor.name.strip().lower()
        if not slug or slug in {"manual", "gdrive", "imports", "bootstrap"}:
            continue
        found = repo.get_property_portal(slug, conn=conn)
        if found is not None:
            return found
    return None


def _infer_browser_fallback_institution_from_path(
    local_path: Path,
    *,
    allowed_root: Path | None,
    conn: Any,
) -> str | None:
    """Resolve a `browser_fallback` institution ID from parent folder names strictly inside `allowed_root`."""
    if allowed_root is None:
        return None
    root = allowed_root.resolve()
    for ancestor in (local_path.parent, local_path.parent.parent):
        resolved_ancestor = ancestor.resolve()
        if resolved_ancestor == root:
            break
        try:
            resolved_ancestor.relative_to(root)
        except ValueError:
            break
        raw_name = ancestor.name.strip()
        slug = raw_name.lower()
        if not slug or slug in {"manual", "gdrive", "imports", "bootstrap"}:
            continue
        row = conn.execute(
            """
            SELECT id
            FROM institutions
            WHERE LOWER(id) = ? AND connector_type = 'browser_fallback'
            ORDER BY (id = ?) DESC, id ASC
            LIMIT 1
            """,
            (slug, raw_name),
        ).fetchone()
        if row is not None:
            return str(row["id"])
    return None


def _safe_needs_review_portal_id(
    local_path: Path,
    *,
    source: str,
    resolved_portal_id: Any,
    allowed_root: Path | None,
    conn: Any,
) -> str | None:
    """Resolve and redact-before-truncate a `portal_id` to preserve on `needs_review` records."""
    raw_portal_id: str | None = None
    if isinstance(resolved_portal_id, str) and resolved_portal_id.strip():
        raw_portal_id = resolved_portal_id.strip()
    elif source == "browser_download":
        raw_portal_id = _infer_browser_fallback_institution_from_path(
            local_path,
            allowed_root=allowed_root,
            conn=conn,
        )
    if not raw_portal_id:
        return None
    scrubbed = redact_secrets(raw_portal_id) or raw_portal_id
    safe_portal_id = _redact_sensitive_preview(scrubbed)[:80].strip()
    return safe_portal_id or None


def ingest_document_manifest(
    repo: LedgerRepository,
    *,
    source: str,
    manifest: list[dict[str, Any]],
    allowed_root: Path | None = None,
    reprocess_needs_review: bool = False,
    out_parsed_doc_ids: list[int] | None = None,
) -> dict[str, Any]:
    """Deduplicate, parse, and record local or Google-Drive-downloaded statements atomically."""
    fx_rate, _ = repo.get_latest_fx_rate("EUR", "USD")
    parsed_count = 0
    skipped_count = 0
    needs_review_items: list[dict[str, Any]] = []
    needs_review_total = 0
    total_preview_chars = 0
    errors: list[dict[str, Any]] = []
    seen_paths_in_batch: set[Path] = set()
    seen_hashes_in_batch: set[str] = set()

    def _append_needs_review(entry: dict[str, Any]) -> None:
        nonlocal needs_review_total, total_preview_chars
        needs_review_total += 1
        if len(needs_review_items) >= MAX_NEEDS_REVIEW_ITEMS:
            return
        preview_txt = entry.get("raw_preview_text")
        if isinstance(preview_txt, str):
            redacted = _redact_sensitive_preview(preview_txt)
            if total_preview_chars + len(redacted) > MAX_TOTAL_PREVIEW_CHARS:
                entry = {**entry, "raw_preview_text": None, "preview_truncated": True}
            else:
                total_preview_chars += len(redacted)
                entry = {**entry, "raw_preview_text": redacted}
        needs_review_items.append(entry)

    for item in manifest:
        if not isinstance(item, dict):
            errors.append({"filename": "unknown", "error": "Manifest item must be a dict."})
            continue
        raw_local = str(item.get("local_path") or "")
        filename = str(item.get("filename") or item.get("name") or Path(raw_local).name)
        try:
            local_path = (
                resolve_confined_path(raw_local, allowed_root)
                if allowed_root is not None
                else Path(raw_local).resolve()
            )
        except ValueError as exc:
            errors.append({"filename": filename, "error": str(exc)})
            continue

        if not local_path.exists() or not local_path.is_file():
            errors.append({"filename": filename, "error": f"File not found: {filename}"})
            continue

        if local_path in seen_paths_in_batch:
            skipped_count += 1
            continue
        seen_paths_in_batch.add(local_path)

        try:
            file_hash = sha256_file(local_path)
        except OSError as exc:
            errors.append(
                {"filename": filename, "error": f"Could not read file '{filename}': {_sanitize_ingestion_error(exc)}"}
            )
            continue
        if file_hash in seen_hashes_in_batch:
            skipped_count += 1
            continue
        seen_hashes_in_batch.add(file_hash)

        raw_ext_id = item.get("file_id") or item.get("external_id")
        external_id = str(raw_ext_id).strip() if raw_ext_id is not None and str(raw_ext_id).strip() else None
        modified_time = item.get("modified_time") or item.get("modifiedTime")
        raw_source_url = item.get("source_url")
        try:
            source_url = _validate_source_url(raw_source_url)
        except ValueError as exc:
            errors.append({"filename": filename, "error": str(exc)})
            continue
        if not source_url and source == "gdrive" and external_id:
            if GDRIVE_EXTERNAL_ID_RE.match(external_id):
                source_url = f"https://drive.google.com/file/d/{external_id}/view"
            else:
                errors.append(
                    {
                        "filename": filename,
                        "error": "Invalid Google Drive file_id/external_id format.",
                    }
                )
                continue

        mime_type = str(item.get("mime_type") or item.get("mimeType") or "").lower()
        suffix = local_path.suffix.lower()

        try:
            with repo.immediate_transaction() as conn:
                existing = repo.find_existing_document(
                    source_type=source,
                    external_id=external_id,
                    modified_time=modified_time,
                    file_hash_sha256=file_hash,
                    conn=conn,
                )
                if existing and existing["status"] in {"parsed", "ignored"}:
                    skipped_count += 1
                    continue
                existing_mime = str(existing.get("mime_type") or "").lower() if existing else ""
                effective_mime = mime_type or existing_mime

                is_reparseable_structured = (
                    suffix in {".csv", ".tsv", ".ofx", ".qfx", ".xlsx", ".xml"}
                    or "spreadsheetml.sheet" in effective_mime
                    or bool(reprocess_needs_review)
                )
                if existing and existing["status"] == "needs_review" and not is_reparseable_structured:
                    existing_item: dict[str, Any] = {
                        "document_id": existing["id"],
                        "filename": existing["filename"],
                        "source_url": existing.get("source_url"),
                        "raw_preview_text": existing.get("raw_preview_text"),
                    }
                    existing_summary_raw = existing.get("extracted_summary_json")
                    if isinstance(existing_summary_raw, str) and existing_summary_raw.strip():
                        try:
                            existing_summary_obj = json.loads(existing_summary_raw)
                            if isinstance(existing_summary_obj, dict):
                                existing_item["extracted_summary"] = existing_summary_obj
                        except ValueError:
                            pass
                    _append_needs_review(existing_item)
                    continue

                if existing:
                    doc_id = int(existing["id"])
                    repo.update_ingested_document_status(doc_id, status="needs_review", conn=conn)
                else:
                    doc_id = repo.record_ingested_document(
                        {
                            "source_type": source,
                            "external_id": external_id,
                            "source_url": source_url,
                            "folder_id": item.get("folder_id"),
                            "filename": filename,
                            "mime_type": mime_type or suffix,
                            "file_hash_sha256": file_hash,
                            "modified_time": modified_time,
                            "parser_used": None,
                            "status": "needs_review",
                            "raw_preview_text": None,
                        },
                        conn=conn,
                    )

                portal_row = _infer_portal_from_path(
                    repo,
                    local_path,
                    item.get("portal_id"),
                    conn=conn,
                )
                resolved_portal_id = str(portal_row["id"]) if portal_row else (item.get("portal_id") or None)
                explicit_hint = str(item.get("parser_hint") or "").strip().lower()
                effective_hint = (
                    explicit_hint
                    if explicit_hint and explicit_hint != "auto"
                    else (str(portal_row.get("parser_hint") or "auto").lower() if portal_row else (explicit_hint or "auto"))
                )

                parsed_result = dispatch_statement_parser(
                    local_path,
                    repo,
                    document_id=doc_id,
                    parser_hint=effective_hint,
                    mime_type=effective_mime,
                    default_account_id=item.get("account_id") or item.get("institution_id"),
                    default_property_id=item.get("property_id"),
                    portal_id=resolved_portal_id,
                    fx_usd_per_eur=fx_rate,
                    conn=conn,
                )

                if parsed_result is not None:
                    parser_name, summary = parsed_result
                    if summary.get("requires_review"):
                        if parser_name in {"mortgage_pdf", "mortgage_csv"}:
                            preview = (
                                f"[Unmatched mortgage statement ({parser_name}); review extracted_summary "
                                "and confirm target mortgage/property]"
                            )
                        elif suffix == ".pdf" or "pdf" in effective_mime:
                            preview = extract_pdf_preview(local_path)
                        elif suffix in TEXT_PREVIEW_EXTENSIONS:
                            preview = _read_bounded_text_preview(local_path)
                        else:
                            preview = f"[Unmatched statement ({parser_name}); confirm target property or mortgage]"
                        persisted_summary = dict(summary)
                        safe_portal_id = _safe_needs_review_portal_id(
                            local_path,
                            source=source,
                            resolved_portal_id=resolved_portal_id,
                            allowed_root=allowed_root,
                            conn=conn,
                        )
                        summary_inst = persisted_summary.get("institution_id")
                        has_specific_inst = isinstance(summary_inst, str) and bool(summary_inst.strip()) and summary_inst.strip() != "statement_imports"
                        existing_portal_val = persisted_summary.get("portal_id")
                        has_portal_id = isinstance(existing_portal_val, str) and bool(existing_portal_val.strip())
                        if safe_portal_id and not has_portal_id and not has_specific_inst:
                            persisted_summary["portal_id"] = safe_portal_id
                        repo.update_ingested_document_status(
                            doc_id,
                            status="needs_review",
                            parser_used=parser_name,
                            extracted_summary=persisted_summary,
                            raw_preview_text=preview,
                            conn=conn,
                        )
                        if resolved_portal_id and portal_row is not None:
                            repo.update_property_portal_sync_state(
                                resolved_portal_id,
                                status="needs_review",
                                conn=conn,
                            )
                        _append_needs_review(
                            {
                                "document_id": doc_id,
                                "filename": filename,
                                "source_url": source_url,
                                "parser_used": parser_name,
                                "parser_hint": effective_hint,
                                "extracted_summary": persisted_summary,
                                "raw_preview_text": preview,
                            }
                        )
                    else:
                        repo.update_ingested_document_status(
                            doc_id,
                            status="parsed",
                            parser_used=parser_name,
                            extracted_summary=summary,
                            conn=conn,
                        )
                        synced_now = utc_now_iso()
                        if source == "browser_download":
                            touched_accounts = sorted(
                                {str(a) for a in (summary.get("accounts") or []) if isinstance(a, str) and a}
                            )
                            if touched_accounts:
                                placeholders = ",".join("?" for _ in touched_accounts)
                                inst_rows = conn.execute(
                                    f"""
                                    SELECT DISTINCT i.id
                                    FROM accounts a
                                    JOIN institutions i ON i.id = a.institution_id
                                    WHERE a.id IN ({placeholders})
                                      AND i.connector_type = 'browser_fallback'
                                    """,  # noqa: S608
                                    touched_accounts,
                                ).fetchall()
                                for inst_row in inst_rows:
                                    repo.update_institution_sync_state(
                                        str(inst_row["id"]),
                                        status="ok",
                                        synced_at=synced_now,
                                        error=None,
                                        conn=conn,
                                    )
                            # Only a configured `property_portals` row can mark its same-id `browser_fallback`
                            # institution fresh, so an arbitrary manifest `portal_id` never masks staleness.
                            if resolved_portal_id and portal_row is not None:
                                portal_inst_row = conn.execute(
                                    "SELECT id FROM institutions WHERE id = ? AND connector_type = 'browser_fallback'",
                                    (resolved_portal_id,),
                                ).fetchone()
                                if portal_inst_row is not None:
                                    repo.update_institution_sync_state(
                                        resolved_portal_id,
                                        status="ok",
                                        synced_at=synced_now,
                                        error=None,
                                        conn=conn,
                                    )
                        if resolved_portal_id and portal_row is not None:
                            repo.update_property_portal_sync_state(
                                resolved_portal_id,
                                status="ok",
                                synced_at=synced_now,
                                conn=conn,
                            )
                        parsed_count += 1
                        if out_parsed_doc_ids is not None:
                            out_parsed_doc_ids.append(doc_id)
                else:
                    if suffix == ".pdf" or "pdf" in effective_mime:
                        preview = extract_pdf_preview(local_path)
                    elif suffix in TEXT_PREVIEW_EXTENSIONS:
                        preview = _read_bounded_text_preview(local_path)
                    else:
                        preview = f"[Binary file ({suffix or effective_mime}); manual or dedicated parser required]"

                    safe_portal_id = _safe_needs_review_portal_id(
                        local_path,
                        source=source,
                        resolved_portal_id=resolved_portal_id,
                        allowed_root=allowed_root,
                        conn=conn,
                    )
                    needs_review_summary: dict[str, Any] | None = (
                        {"portal_id": safe_portal_id} if safe_portal_id else None
                    )
                    repo.update_ingested_document_status(
                        doc_id,
                        status="needs_review",
                        extracted_summary=needs_review_summary,
                        raw_preview_text=preview,
                        conn=conn,
                    )
                    needs_review_item: dict[str, Any] = {
                        "document_id": doc_id,
                        "filename": filename,
                        "source_url": source_url,
                        "parser_hint": effective_hint,
                        "raw_preview_text": preview,
                    }
                    if needs_review_summary is not None:
                        needs_review_item["extracted_summary"] = needs_review_summary
                    _append_needs_review(needs_review_item)
        except Exception as exc:  # noqa: BLE001
            errors.append({"filename": filename, "error": _sanitize_ingestion_error(exc)})

    result: dict[str, Any] = {
        "source": source,
        "parsed": parsed_count,
        "skipped_duplicate": skipped_count,
        "needs_review_count": needs_review_total,
        "needs_review": needs_review_items,
        "errors": errors,
    }
    if needs_review_total > len(needs_review_items):
        result["needs_review_truncated"] = True
    return result


def _validate_finite_float(
    raw: Any,
    field: str,
    *,
    min_value: float = 0.0,
    max_value: float = MAX_MONETARY_VALUE,
    allow_none: bool = False,
    default: float | None = None,
) -> float | None:
    if raw is None:
        if default is not None:
            return default
        if allow_none:
            return None
        raise ValueError(f"Field '{field}' is required.")
    if isinstance(raw, bool):
        raise ValueError(f"Field '{field}' must be numeric, not boolean.")
    try:
        val = float(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Field '{field}' must be numeric.") from exc
    if not math.isfinite(val):
        raise ValueError(f"Field '{field}' must be a finite number.")
    if val < min_value or val > max_value:
        raise ValueError(f"Field '{field}' must be between {min_value} and {max_value}.")
    return round(val, 4)


def _validate_strict_iso_day(raw: Any, field: str, *, allow_none: bool = False) -> str | None:
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        if allow_none:
            return None
        raise ValueError(f"Field '{field}' is required (YYYY-MM-DD).")
    if not isinstance(raw, str):
        raise ValueError(f"Field '{field}' must be a YYYY-MM-DD string.")
    s = raw.strip()
    if not STRICT_ISO_DAY_RE.match(s):
        raise ValueError(f"Field '{field}' must match YYYY-MM-DD.")
    try:
        date.fromisoformat(s)
    except ValueError as exc:
        raise ValueError(f"Field '{field}' is not a valid calendar date: '{s}'.") from exc
    return s


def _validate_strict_month(raw: Any, field: str) -> str:
    if not isinstance(raw, str) or not STRICT_MONTH_RE.match(raw.strip()):
        raise ValueError(f"Field '{field}' must match YYYY-MM (1900-01..2099-12).")
    return raw.strip()


def _validate_strict_currency(raw: Any, *, default: str = "USD") -> str:
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return default
    if not isinstance(raw, str):
        raise ValueError("Field 'currency' must be a 3-letter ISO currency code.")
    ccy = raw.strip().upper()
    if not ISO_CURRENCY_RE.match(ccy):
        raise ValueError(f"Invalid currency '{ccy}': expected a 3-letter ISO code (e.g. USD, EUR).")
    return ccy


def _require_active_property(conn: Any, raw_prop_id: Any) -> dict[str, Any]:
    if not isinstance(raw_prop_id, str) or not raw_prop_id.strip():
        raise ValueError("Field 'property_id' must be a non-empty string.")
    prop_id = raw_prop_id.strip()
    row = conn.execute(
        "SELECT id, currency, property_role, active FROM properties WHERE id = ? AND active = 1",
        (prop_id,),
    ).fetchone()
    if row is None:
        raise ValueError(f"Active property '{prop_id}' not found.")
    return dict(row)


def _extract_doc_portal_id(doc: dict[str, Any]) -> str | None:
    """Return a preserved `portal_id` or `institution_id` string from a document's summary JSON."""
    summary_raw = doc.get("extracted_summary_json")
    if isinstance(summary_raw, str) and summary_raw.strip():
        try:
            summary_obj = json.loads(summary_raw)
            if isinstance(summary_obj, dict):
                cand = summary_obj.get("portal_id") or summary_obj.get("institution_id")
                if isinstance(cand, str) and cand.strip():
                    return cand.strip()
        except ValueError:
            return None
    return None


def _refresh_browser_fallback_institutions(
    repo: LedgerRepository,
    conn: Any,
    *,
    doc: dict[str, Any],
    account_inst_ids: list[str],
    payload_inst_id: str | None,
    doc_portal_id: str | None,
) -> None:
    """Mark owning `browser_fallback` institutions fresh on confirmed `browser_download` commits.

    When one or more touched accounts belong directly to `browser_fallback` institutions, refresh
    those owning institutions only (never an unrelated mismatched `payload_inst_id` / `doc_portal_id`).
    Otherwise (e.g., accounts housed under `statement_imports`), refresh the first matching
    `browser_fallback` institution from `(payload_inst_id, doc_portal_id)`.
    """
    if doc.get("source_type") != "browser_download":
        return

    seen_acct_insts: list[str] = []
    for inst_id in account_inst_ids:
        if inst_id and inst_id not in seen_acct_insts:
            seen_acct_insts.append(inst_id)

    owning_bf_ids: list[str] = []
    for inst_id in seen_acct_insts:
        bf_row = conn.execute(
            "SELECT id FROM institutions WHERE id = ? AND connector_type = 'browser_fallback'",
            (inst_id,),
        ).fetchone()
        if bf_row is not None:
            owning_bf_ids.append(str(bf_row["id"]))

    synced_now = utc_now_iso()
    if owning_bf_ids:
        for inst_id in owning_bf_ids:
            repo.update_institution_sync_state(
                inst_id,
                status="ok",
                synced_at=synced_now,
                error=None,
                conn=conn,
            )
        return

    fallback_candidates: list[str] = []
    for cand in (payload_inst_id, doc_portal_id):
        if cand and cand not in fallback_candidates:
            fallback_candidates.append(cand)
    for cand_id in fallback_candidates:
        bf_row = conn.execute(
            "SELECT id FROM institutions WHERE id = ? AND connector_type = 'browser_fallback'",
            (cand_id,),
        ).fetchone()
        if bf_row is not None:
            repo.update_institution_sync_state(
                str(bf_row["id"]),
                status="ok",
                synced_at=synced_now,
                error=None,
                conn=conn,
            )
            break


def commit_reviewed_statement(
    repo: LedgerRepository,
    *,
    document_id: int,
    record_type: str,
    payload: dict[str, Any],
) -> dict[str, Any]:
    """Commit human-verified structured fields from a `needs_review` document atomically."""
    if not isinstance(payload, dict):
        raise ValueError("payload must be a JSON object.")
    doc = repo.get_ingested_document(document_id)
    if not doc:
        raise ValueError(f"Document ID {document_id} not found")

    committed_count = 1
    sanitized_summary: dict[str, Any] = {"record_type": record_type, "committed_count": 1}
    doc_portal_id = _extract_doc_portal_id(doc)
    raw_payload_inst = payload.get("institution_id")
    payload_inst_id = raw_payload_inst.strip() if isinstance(raw_payload_inst, str) and raw_payload_inst.strip() else None

    with repo.immediate_transaction() as conn:
        if record_type == "property_cashflow":
            batch = payload.get("cashflows")
            if batch is not None:
                if not isinstance(batch, list) or not batch or len(batch) > MAX_COMMIT_BATCH_ITEMS:
                    raise ValueError(f"cashflows must be a non-empty list of at most {MAX_COMMIT_BATCH_ITEMS} objects.")
                items = batch
            else:
                items = [payload]
            committed_count = len(items)
            prop_ids: list[str] = []
            months: list[str] = []
            for item in items:
                if not isinstance(item, dict):
                    raise ValueError("Each property_cashflow item must be an object.")
                prop_row = _require_active_property(conn, item.get("property_id"))
                prop_id = str(prop_row["id"])
                if str(prop_row.get("property_role") or "").strip().lower() == "primary_residence":
                    raise ValueError(
                        f"Property '{prop_id}' is a primary_residence and cannot record rental property_cashflow."
                    )
                mo = _validate_strict_month(item.get("month"), "month")
                ccy = _validate_strict_currency(item.get("currency"), default=str(prop_row.get("currency") or "USD"))
                clean_cf: dict[str, Any] = {
                    "property_id": prop_id,
                    "month": mo,
                    "currency": ccy,
                    "gross_rent": _validate_finite_float(item.get("gross_rent"), "gross_rent", default=0.0),
                    "vacancy_loss": _validate_finite_float(item.get("vacancy_loss"), "vacancy_loss", default=0.0),
                    "management_fee": _validate_finite_float(item.get("management_fee"), "management_fee", default=0.0),
                    "repairs_maintenance": _validate_finite_float(
                        item.get("repairs_maintenance"), "repairs_maintenance", default=0.0
                    ),
                    "capex": _validate_finite_float(item.get("capex"), "capex", default=0.0),
                    "taxes_insurance_hoa": _validate_finite_float(
                        item.get("taxes_insurance_hoa"), "taxes_insurance_hoa", default=0.0
                    ),
                    "utilities_other": _validate_finite_float(
                        item.get("utilities_other"), "utilities_other", default=0.0
                    ),
                    "debt_service": _validate_finite_float(item.get("debt_service"), "debt_service", default=0.0),
                    "owner_draw": _validate_finite_float(item.get("owner_draw"), "owner_draw", default=0.0),
                    "beginning_reserve": _validate_finite_float(
                        item.get("beginning_reserve"),
                        "beginning_reserve",
                        min_value=-MAX_MONETARY_VALUE,
                        allow_none=True,
                    ),
                    "ending_reserve": _validate_finite_float(
                        item.get("ending_reserve"),
                        "ending_reserve",
                        min_value=-MAX_MONETARY_VALUE,
                        allow_none=True,
                    ),
                    "checksum_verified": bool(item.get("checksum_verified", False)),
                    "source": (str(item.get("source") or "").strip()[:64] or f"{doc['source_type']}_verified"),
                    "source_document_id": document_id,
                }
                repo.upsert_property_cashflow(clean_cf, conn=conn)
                if prop_id not in prop_ids:
                    prop_ids.append(prop_id)
                if mo not in months:
                    months.append(mo)
            sanitized_summary = {
                "record_type": "property_cashflow",
                "property_ids": prop_ids[:25],
                "months": sorted(months)[:24],
                "committed_count": committed_count,
            }
        elif record_type == "mortgage_update":
            raw_id = payload.get("id")
            if not isinstance(raw_id, str) or not raw_id.strip() or len(raw_id.strip()) > 80:
                raise ValueError("mortgage_update requires a non-empty string 'id' (<= 80 chars).")
            mtg_id = raw_id.strip()
            prop_row = _require_active_property(conn, payload.get("property_id"))
            prop_id = str(prop_row["id"])
            existing_mtg = repo.get_mortgage(mtg_id, conn=conn)
            if existing_mtg is not None and str(existing_mtg["property_id"]) != prop_id:
                raise ValueError(
                    f"Mortgage '{mtg_id}' belongs to property '{existing_mtg['property_id']}', not '{prop_id}'."
                )
            raw_mono = payload.get("monotonic_balance_date", False)
            if not isinstance(raw_mono, bool):
                raise ValueError("monotonic_balance_date must be a boolean.")
            ccy = _validate_strict_currency(
                payload.get("currency"),
                default=str((existing_mtg or prop_row).get("currency") or "USD"),
            )
            masked_suffix: str | None = None
            has_loan_suffix = "loan_suffix" in payload
            if has_loan_suffix:
                masked_suffix = normalize_loan_suffix(payload.get("loan_suffix"))
            elif existing_mtg is not None:
                masked_suffix = existing_mtg.get("loan_suffix")

            clean_mtg: dict[str, Any] = {
                "id": mtg_id,
                "property_id": prop_id,
                "currency": ccy,
                "principal_balance": _validate_finite_float(
                    payload.get("principal_balance"),
                    "principal_balance",
                    default=float(existing_mtg["principal_balance"]) if existing_mtg is not None else None,
                ),
                "interest_rate_pct": _validate_finite_float(
                    payload.get("interest_rate_pct"),
                    "interest_rate_pct",
                    min_value=0.0,
                    max_value=50.0,
                    default=float(existing_mtg["interest_rate_pct"]) if existing_mtg is not None else 0.0,
                ),
                "monthly_pi": _validate_finite_float(
                    payload.get("monthly_pi"),
                    "monthly_pi",
                    default=float(existing_mtg["monthly_pi"]) if existing_mtg is not None else 0.0,
                ),
                "monthly_escrow": _validate_finite_float(
                    payload.get("monthly_escrow"),
                    "monthly_escrow",
                    default=float(existing_mtg["monthly_escrow"]) if existing_mtg is not None else 0.0,
                ),
                "source_document_id": document_id,
            }
            if "servicer" in payload:
                srv = payload.get("servicer")
                if srv is not None and not isinstance(srv, str):
                    raise ValueError("servicer must be a string.")
                clean_mtg["servicer"] = _redact_sensitive_preview(srv.strip()[:120]) if isinstance(srv, str) and srv.strip() else None
            if has_loan_suffix:
                clean_mtg["loan_suffix"] = masked_suffix
            if "maturity_date" in payload:
                clean_mtg["maturity_date"] = _validate_strict_iso_day(payload.get("maturity_date"), "maturity_date", allow_none=True)
            if "balance_as_of" in payload:
                clean_mtg["balance_as_of"] = _validate_strict_iso_day(payload.get("balance_as_of"), "balance_as_of", allow_none=True)
            if "escrow_balance" in payload:
                clean_mtg["escrow_balance"] = _validate_finite_float(
                    payload.get("escrow_balance"),
                    "escrow_balance",
                    min_value=-MAX_MONETARY_VALUE,
                    allow_none=True,
                )
            for bfield in ("escrow_includes_tax", "escrow_includes_insurance"):
                if bfield in payload:
                    if not isinstance(payload[bfield], bool):
                        raise ValueError(f"Field '{bfield}' must be a boolean.")
                    clean_mtg[bfield] = payload[bfield]
            repo.upsert_mortgage(clean_mtg, monotonic_balance_date=raw_mono, conn=conn)

            pay_entry = payload.get("payment_entry")
            if pay_entry is not None:
                if not isinstance(pay_entry, dict):
                    raise ValueError("payment_entry must be an object.")
                pe_prop = str(pay_entry.get("property_id") or prop_id).strip()
                pe_mtg = str(pay_entry.get("mortgage_id") or mtg_id).strip()
                if pe_prop != prop_id or pe_mtg != mtg_id:
                    raise ValueError("payment_entry property_id and mortgage_id must match the target mortgage.")
                pe_date = _validate_strict_iso_day(pay_entry.get("entry_date"), "payment_entry.entry_date")
                if pe_date is None:
                    raise ValueError("payment_entry.entry_date is required.")
                pe_month = _validate_strict_month(pay_entry.get("period_month") or pe_date[:7], "payment_entry.period_month")
                pe_type = str(pay_entry.get("entry_type") or "mortgage_payment").strip()
                if pe_type not in ALLOWED_PROPERTY_LEDGER_ENTRY_TYPES:
                    raise ValueError(f"Invalid payment_entry.entry_type '{pe_type}'.")
                repo.upsert_property_ledger_entry(
                    {
                        "property_id": prop_id,
                        "mortgage_id": mtg_id,
                        "entry_date": pe_date,
                        "period_month": pe_month,
                        "entry_type": pe_type,
                        "currency": _validate_strict_currency(pay_entry.get("currency"), default=ccy),
                        "amount_total": _validate_finite_float(pay_entry.get("amount_total"), "payment_entry.amount_total"),
                        "principal_amount": _validate_finite_float(pay_entry.get("principal_amount"), "payment_entry.principal_amount", default=0.0),
                        "interest_amount": _validate_finite_float(pay_entry.get("interest_amount"), "payment_entry.interest_amount", default=0.0),
                        "escrow_amount": _validate_finite_float(pay_entry.get("escrow_amount"), "payment_entry.escrow_amount", default=0.0),
                        "fee_amount": _validate_finite_float(pay_entry.get("fee_amount"), "payment_entry.fee_amount", default=0.0),
                        "ending_balance": _validate_finite_float(
                            pay_entry.get("ending_balance"),
                            "payment_entry.ending_balance",
                            min_value=-MAX_MONETARY_VALUE,
                            allow_none=True,
                        ),
                        "payee": _redact_sensitive_preview(str(pay_entry.get("payee") or clean_mtg.get("servicer") or "").strip()[:120]) or None,
                        "description": _redact_sensitive_preview(str(pay_entry.get("description") or "").strip()[:240]) or None,
                        "external_ref": str(pay_entry.get("external_ref") or "").strip()[:160] or None,
                        "source": (str(pay_entry.get("source") or "").strip()[:64] or f"{doc['source_type']}_verified"),
                        "source_document_id": document_id,
                    },
                    conn=conn,
                )
            sanitized_summary = {
                "record_type": "mortgage_update",
                "mortgage_id": mtg_id,
                "property_id": prop_id,
                "loan_suffix": masked_suffix,
                "currency": ccy,
                "principal_balance": clean_mtg["principal_balance"],
                "balance_as_of": clean_mtg.get("balance_as_of"),
                "committed_count": 1,
            }
        elif record_type == "property_ledger_entry":
            batch = payload.get("entries")
            if batch is not None:
                if not isinstance(batch, list) or not batch or len(batch) > MAX_COMMIT_BATCH_ITEMS:
                    raise ValueError(f"entries must be a non-empty list of at most {MAX_COMMIT_BATCH_ITEMS} objects.")
                items = batch
            else:
                items = [payload]
            committed_count = len(items)
            prop_ids_le: list[str] = []
            entry_types_le: list[str] = []
            for item in items:
                if not isinstance(item, dict):
                    raise ValueError("Each property_ledger_entry item must be an object.")
                prop_row = _require_active_property(conn, item.get("property_id"))
                prop_id = str(prop_row["id"])
                e_date = _validate_strict_iso_day(item.get("entry_date"), "entry_date")
                if e_date is None:
                    raise ValueError("entry_date is required.")
                e_month = _validate_strict_month(item.get("period_month") or e_date[:7], "period_month")
                e_type = str(item.get("entry_type") or "").strip()
                if e_type not in ALLOWED_PROPERTY_LEDGER_ENTRY_TYPES:
                    raise ValueError(f"Invalid entry_type '{e_type}'.")
                if e_type == "rent_credit" and str(prop_row.get("property_role") or "").strip().lower() == "primary_residence":
                    raise ValueError(
                        f"Property '{prop_id}' is a primary_residence and cannot record rental 'rent_credit' entries."
                    )
                raw_mtg_id = item.get("mortgage_id")
                mtg_id_val: str | None = None
                if raw_mtg_id is not None and str(raw_mtg_id).strip():
                    mtg_id_val = str(raw_mtg_id).strip()
                    m_row = repo.get_mortgage(mtg_id_val, conn=conn)
                    if m_row is None or not m_row.get("active"):
                        raise ValueError(f"Active mortgage '{mtg_id_val}' not found.")
                    if str(m_row["property_id"]) != prop_id:
                        raise ValueError(
                            f"Mortgage '{mtg_id_val}' belongs to property '{m_row['property_id']}', not '{prop_id}'."
                        )
                ccy = _validate_strict_currency(item.get("currency"), default=str(prop_row.get("currency") or "USD"))
                clean_entry = {
                    "property_id": prop_id,
                    "mortgage_id": mtg_id_val,
                    "entry_date": e_date,
                    "period_month": e_month,
                    "entry_type": e_type,
                    "currency": ccy,
                    "amount_total": _validate_finite_float(item.get("amount_total"), "amount_total"),
                    "principal_amount": _validate_finite_float(item.get("principal_amount"), "principal_amount", default=0.0),
                    "interest_amount": _validate_finite_float(item.get("interest_amount"), "interest_amount", default=0.0),
                    "escrow_amount": _validate_finite_float(item.get("escrow_amount"), "escrow_amount", default=0.0),
                    "fee_amount": _validate_finite_float(item.get("fee_amount"), "fee_amount", default=0.0),
                    "ending_balance": _validate_finite_float(
                        item.get("ending_balance"),
                        "ending_balance",
                        min_value=-MAX_MONETARY_VALUE,
                        allow_none=True,
                    ),
                    "payee": _redact_sensitive_preview(str(item.get("payee") or "").strip()[:120]) or None,
                    "description": _redact_sensitive_preview(str(item.get("description") or "").strip()[:240]) or None,
                    "external_ref": str(item.get("external_ref") or "").strip()[:160] or None,
                    "source": (str(item.get("source") or "").strip()[:64] or f"{doc['source_type']}_verified"),
                    "source_document_id": document_id,
                }
                repo.upsert_property_ledger_entry(clean_entry, conn=conn)
                if prop_id not in prop_ids_le:
                    prop_ids_le.append(prop_id)
                if e_type not in entry_types_le:
                    entry_types_le.append(e_type)
            sanitized_summary = {
                "record_type": "property_ledger_entry",
                "property_ids": prop_ids_le[:25],
                "entry_types": sorted(entry_types_le),
                "committed_count": committed_count,
            }
        elif record_type == "holding_snapshot":
            raw_acc_id = payload.get("account_id")
            if not isinstance(raw_acc_id, str) or not raw_acc_id.strip() or len(raw_acc_id.strip()) > 80:
                raise ValueError("holding_snapshot requires a non-empty 'account_id' (<= 80 chars).")
            acc_id = raw_acc_id.strip()
            raw_ticker = payload.get("ticker")
            if not isinstance(raw_ticker, str) or not raw_ticker.strip() or len(raw_ticker.strip()) > 40:
                raise ValueError("holding_snapshot requires a non-empty 'ticker' (<= 40 chars).")
            ticker = raw_ticker.strip()
            as_of = _validate_strict_iso_day(payload.get("as_of_date"), "as_of_date")
            fx_rate, _ = repo.get_latest_fx_rate("EUR", "USD")
            ccy = _validate_strict_currency(payload.get("currency"), default="USD")

            acc_row = conn.execute("SELECT id, institution_id FROM accounts WHERE id = ?", (acc_id,)).fetchone()
            if acc_row is None:
                raw_inst_id = payload_inst_id or doc_portal_id
                if not raw_inst_id:
                    raise ValueError(f"Account '{acc_id}' not found.")
                inst_id = raw_inst_id
                inst_row = conn.execute("SELECT id, connector_type FROM institutions WHERE id = ?", (inst_id,)).fetchone()
                if inst_row is None:
                    raise ValueError(f"Institution '{inst_id}' not found.")
                if str(inst_row["connector_type"] or "") == "market_data":
                    raise ValueError(f"Cannot attach holdings account to market_data institution '{inst_id}'.")
                acct_type_str = str(payload.get("account_type") or AccountType.OTHER.value).strip().lower()
                allowed_acct_types = {t.value for t in AccountType}
                if acct_type_str not in allowed_acct_types:
                    raise ValueError(f"Unsupported account_type '{acct_type_str}'.")
                default_bucket = DEFAULT_TAX_BUCKET_BY_TYPE[AccountType(acct_type_str)].value
                tax_bucket_str = str(payload.get("tax_bucket") or default_bucket).strip().lower()
                allowed_buckets = {b.value for b in TaxBucket}
                if tax_bucket_str not in allowed_buckets:
                    raise ValueError(f"Unsupported tax_bucket '{tax_bucket_str}'.")
                acct_name = _redact_sensitive_preview(str(payload.get("account_name") or acc_id).strip()[:120]) or acc_id
                repo.upsert_account(
                    {
                        "id": acc_id,
                        "institution_id": inst_id,
                        "name": acct_name,
                        "account_type": acct_type_str,
                        "tax_bucket": tax_bucket_str,
                        "currency": ccy,
                        "balance_local": 0.0,
                        "balance_as_of": as_of,
                        "institution_locked": inst_id != "statement_imports",
                        "active": True,
                    },
                    conn=conn,
                )
                acc_inst_id = inst_id
            else:
                acc_inst_id = str(acc_row["institution_id"])

            qty = _validate_finite_float(payload.get("quantity"), "quantity")
            if qty is None:
                raise ValueError("quantity is required.")
            price_opt = _validate_finite_float(payload.get("market_price_local"), "market_price_local", allow_none=True)
            mv_opt = _validate_finite_float(payload.get("market_value_local"), "market_value_local", allow_none=True)
            if mv_opt is None:
                if price_opt is None:
                    price_opt = 0.0
                mv_local = round(qty * price_opt, 2)
            else:
                mv_local = round(mv_opt, 2)
            price_local = price_opt if price_opt is not None else (round(abs(mv_local / qty), 4) if abs(qty) > 1e-9 else 0.0)
            mv_usd, _ = repo.convert_to_usd(mv_local, ccy)
            cost_basis_local = _validate_finite_float(payload.get("cost_basis_local"), "cost_basis_local", default=0.0)
            repo.upsert_holding(
                {
                    "account_id": acc_id,
                    "as_of_date": as_of,
                    "ticker": ticker,
                    "normalized_ticker": normalize_ticker_for_yahoo(ticker),
                    "name": _redact_sensitive_preview(str(payload.get("name") or ticker).strip()[:120]),
                    "asset_category": str(payload.get("asset_category") or "Other").strip()[:64],
                    "currency": ccy,
                    "quantity": qty,
                    "market_price_local": price_local,
                    "market_value_local": mv_local,
                    "market_value_usd": round(mv_usd, 2),
                    "market_value_eur": round(mv_usd / fx_rate if fx_rate > 0 else mv_usd, 2),
                    "cost_basis_local": cost_basis_local,
                    "source": (str(payload.get("source") or "").strip()[:64] or f"{doc['source_type']}_verified"),
                    "source_document_id": document_id,
                },
                conn=conn,
            )
            _refresh_browser_fallback_institutions(
                repo,
                conn,
                doc=doc,
                account_inst_ids=[acc_inst_id],
                payload_inst_id=payload_inst_id,
                doc_portal_id=doc_portal_id,
            )
            sanitized_summary = {
                "record_type": "holding_snapshot",
                "account_id": acc_id,
                "ticker": ticker,
                "as_of_date": as_of,
                "currency": ccy,
                "market_price_local": price_local,
                "market_value_local": mv_local,
                "committed_count": 1,
            }
        elif record_type == "tax_document_summary":
            form_type = str(payload.get("form_type") or "tax_document").strip()[:64]
            tax_year = payload.get("tax_year")
            if tax_year is not None:
                if isinstance(tax_year, bool) or not isinstance(tax_year, int) or not (1900 <= tax_year <= 2100):
                    raise ValueError("tax_year must be an integer between 1900 and 2100.")
            payer_raw = payload.get("payer")
            payer = _redact_sensitive_preview(str(payer_raw).strip()[:120]) if isinstance(payer_raw, str) and payer_raw.strip() else None
            raw_totals = payload.get("totals")
            clean_totals: dict[str, float] = {}
            if raw_totals is not None:
                if not isinstance(raw_totals, dict) or len(raw_totals) > 50:
                    raise ValueError("totals must be an object with at most 50 entries.")
                for k, v in raw_totals.items():
                    if not isinstance(k, str) or not k.strip() or len(k) > 80:
                        raise ValueError("Each totals key must be a non-empty string (<= 80 chars).")
                    val = _validate_finite_float(v, f"totals.{k}", min_value=-MAX_MONETARY_VALUE)
                    if val is None:
                        raise ValueError(f"totals.{k} is required.")
                    clean_totals[k.strip()] = val
            sanitized_summary = {
                "record_type": "tax_document_summary",
                "form_type": form_type,
                "tax_year": tax_year,
                "payer": payer,
                "totals": clean_totals,
                "committed_count": 1,
            }
        elif record_type == "balance_checkpoint":
            raw_items = payload.get("checkpoints")
            if isinstance(raw_items, list):
                if not raw_items or len(raw_items) > 100:
                    raise ValueError("balance_checkpoint 'checkpoints' must be a non-empty list of 1..100 items.")
                cp_items = raw_items
            else:
                cp_items = [payload]
            committed_count = 0
            touched_acct_ids: list[str] = []
            touched_inst_ids: list[str] = []
            cp_dates: list[str] = []
            for cp in cp_items:
                if not isinstance(cp, dict):
                    raise ValueError("Each checkpoint entry must be a JSON object.")
                raw_acc_id = cp.get("account_id")
                if not isinstance(raw_acc_id, str) or not raw_acc_id.strip() or len(raw_acc_id.strip()) > 80:
                    raise ValueError("balance_checkpoint requires a non-empty 'account_id' (<= 80 chars).")
                acc_id = raw_acc_id.strip()
                acc_row = conn.execute("SELECT id, currency, institution_id FROM accounts WHERE id = ?", (acc_id,)).fetchone()
                if acc_row is None:
                    raise ValueError(f"Account '{acc_id}' not found.")
                acc_inst_id = str(acc_row["institution_id"] or "")
                if acc_inst_id and acc_inst_id not in touched_inst_ids:
                    touched_inst_ids.append(acc_inst_id)
                as_of = _validate_strict_iso_day(cp.get("as_of_date"), "as_of_date")
                ccy = _validate_strict_currency(cp.get("currency"), default=str(acc_row["currency"] or "USD"))
                total_val = _validate_finite_float(
                    cp.get("total_value_local"),
                    "total_value_local",
                    min_value=-MAX_MONETARY_VALUE,
                )
                if total_val is None:
                    raise ValueError("balance_checkpoint requires 'total_value_local'.")
                cash_val = _validate_finite_float(
                    cp.get("cash_balance_local"),
                    "cash_balance_local",
                    default=0.0,
                    min_value=-MAX_MONETARY_VALUE,
                )
                hold_val = _validate_finite_float(
                    cp.get("holdings_value_local"),
                    "holdings_value_local",
                    default=round(total_val - (cash_val or 0.0), 2),
                    min_value=-MAX_MONETARY_VALUE,
                )
                repo.upsert_account_balance_history(
                    {
                        "account_id": acc_id,
                        "as_of_date": as_of,
                        "currency": ccy,
                        "cash_balance_local": cash_val or 0.0,
                        "holdings_value_local": hold_val or 0.0,
                        "total_value_local": total_val,
                        "source": str(cp.get("source") or f"{doc['source_type']}_checkpoint").strip()[:64],
                        "source_document_id": document_id,
                    },
                    conn=conn,
                )
                committed_count += 1
                if acc_id not in touched_acct_ids:
                    touched_acct_ids.append(acc_id)
                if as_of:
                    cp_dates.append(as_of)
            _refresh_browser_fallback_institutions(
                repo,
                conn,
                doc=doc,
                account_inst_ids=touched_inst_ids,
                payload_inst_id=payload_inst_id,
                doc_portal_id=doc_portal_id,
            )
            sanitized_summary = {
                "record_type": "balance_checkpoint",
                "account_ids": touched_acct_ids[:25],
                "earliest_date": min(cp_dates) if cp_dates else None,
                "latest_date": max(cp_dates) if cp_dates else None,
                "committed_count": committed_count,
            }
        else:
            raise ValueError(
                f"Unsupported record_type '{record_type}'. Expected one of: "
                "property_cashflow, mortgage_update, property_ledger_entry, holding_snapshot, tax_document_summary, balance_checkpoint."
            )

        repo.update_ingested_document_status(
            document_id,
            status="parsed",
            parser_used=f"verified_{record_type}",
            extracted_summary=sanitized_summary,
            conn=conn,
        )
    return {
        "document_id": document_id,
        "status": "parsed",
        "record_type": record_type,
        "committed_count": committed_count,
        "source_url": doc.get("source_url"),
        "summary": sanitized_summary,
    }


async def list_gdrive_folder_standalone(
    folder: GDriveFolderConfig,
    secret_store: SecretStore,
) -> list[dict[str, Any]]:
    """Optional standalone Google Drive API v3 read-only file lister with pagination."""
    raw_token = secret_store.get_secret("gdrive_oauth", "token_json")
    if not raw_token:
        raise RuntimeError(
            "Standalone gdrive_oauth token not configured. Use Antigravity's built-in "
            "`gdrive readonly` skill workflow from chat or the Connections tab."
        )
    token_data = json.loads(raw_token)
    access_token = token_data.get("access_token")
    if not access_token:
        raise RuntimeError("Stored gdrive_oauth token_json is missing access_token")

    query = f"'{folder.folder_id}' in parents and trashed = false"
    if folder.last_synced_at:
        if not ISO_DATE_RE.match(folder.last_synced_at) or parse_iso_utc(folder.last_synced_at) is None:
            raise ValueError(f"Invalid last_synced_at timestamp: {folder.last_synced_at}")
        query += f" and modifiedTime > '{folder.last_synced_at}'"

    files: list[dict[str, Any]] = []
    page_token: str | None = None
    async with httpx.AsyncClient(timeout=15.0) as client:
        while True:
            params: dict[str, Any] = {
                "q": query,
                "fields": "nextPageToken,files(id,name,mimeType,modifiedTime,md5Checksum,webViewLink)",
                "pageSize": 100,
            }
            if page_token:
                params["pageToken"] = page_token
            resp = await client.get(
                GDRIVE_FILES_API,
                headers={"Authorization": f"Bearer {access_token}"},
                params=params,
            )
            resp.raise_for_status()
            body = resp.json()
            files.extend(body.get("files") or [])
            page_token = body.get("nextPageToken")
            if not page_token:
                break
    return files
