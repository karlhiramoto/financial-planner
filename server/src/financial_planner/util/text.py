"""Control-character, digit-masking, PII-pattern and hashing helpers."""

from __future__ import annotations

import hashlib
import re
from pathlib import Path

CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]")
"""C0 and C1 control characters (plus DEL). Copied verbatim in about a dozen modules today."""

LONG_DIGITS_RE = re.compile(r"\b\d{6,}\b")
"""Runs of 6+ digits treated as account-like identifiers in connector error messages."""

SSN_RE = re.compile(r"\b\d{3}-\d{2}-\d{4}\b")
SSN_LABELED_SPACED_RE = re.compile(
    r"(?i)\b((?:ssn|social[ \t]+security|tax[ \t]+id)"
    r"(?:[ \t]*#[ \t]{0,4}(?:[:\-][ \t]{0,4})?"
    r"|[ \t]+no\.[ \t]{0,4}(?:[:\-][ \t]{0,4})?"
    r"|[ \t]+(?:number|no)(?:[ \t]{0,4}[:\-][ \t]{0,4}|[ \t]{1,4})"
    r"|[ \t]{0,4}[:\-][ \t]{0,4}"
    r"|[ \t]{1,4}))"
    r"(\d{3}[ \t]{1,2}\d{2}[ \t]{1,2}\d{4})(?!\.\d)\b"
)
EIN_RE = re.compile(r"\b\d{2}-\d{7}\b")
ES_DNI_NIE_RE = re.compile(r"\b(?:[XYZ]-?\d{7}|\d{8})-?[A-HJ-NP-TV-Z]\b", re.IGNORECASE)
CARD_NUMBER_RE = re.compile(r"\b(?:\d{4}[- \t]){3}\d{4}\b|\b\d{4}[- \t]\d{6}[- \t]\d{5}\b")
EMAIL_RE = re.compile(r"(?<![A-Za-z0-9._%+-])[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
PII_LONG_DIGITS_RE = re.compile(r"\b\d{7,}\b")
"""PII patterns shared by statement redaction (``gdrive_statements``, ``property_statements``)."""


def mask_digits(text: str) -> str:
    """Mask every 6+ digit run to ``****`` + its last 4 digits, then strip whitespace.

    Sources (identical copies): ``connectors/plaid.py``, ``connectors/simplefin.py``, and
    ``connectors/teller.py`` (``_mask_digits``).
    """
    return LONG_DIGITS_RE.sub(lambda m: f"****{m.group(0)[-4:]}", text).strip()


def mask_account_identifier(raw_acct: str, prefix: str = "acct") -> str:
    """Sanitize and mask any account number / IBAN containing > 4 digits down to its last 4 digits."""
    cleaned = re.sub(r"[^a-zA-Z0-9_-]+", "_", raw_acct.strip()).strip("_").lower()
    if not cleaned:
        return ""
    digits = re.findall(r"\d", cleaned)
    if len(digits) > 4:
        tail4 = "".join(digits[-4:])
        safe_prefix = re.sub(r"[^a-z0-9]+", "_", prefix.lower()).strip("_") or "acct"
        return f"{safe_prefix}_{tail4}"
    return cleaned[:48]


def sha256_file(path: Path, *, chunk_size: int = 65536) -> str:
    """Stream ``path`` through SHA-256 and return the hex digest.

    Sources (identical copies): ``connectors/gdrive_statements.py::sha256_file`` and
    ``backup.py::_sha256_file``.
    """
    if isinstance(chunk_size, bool) or not isinstance(chunk_size, int) or chunk_size <= 0:
        raise ValueError("chunk_size must be a positive integer.")
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(chunk_size), b""):
            h.update(chunk)
    return h.hexdigest()


def stable_id(*parts: object, sep: str = ":", length: int = 24) -> str:
    """Deterministic hex ID: ``sha256(sep.join(str(p) for p in parts))[:length]``.

    Reproduces the ``hashlib.sha256(f"{a}:{b}:...".encode()).hexdigest()[:24]`` pattern used for
    synthetic transaction/holding external IDs, so existing ledger IDs stay identical on migration.
    """
    if not parts:
        raise ValueError("stable_id requires at least one part.")
    if isinstance(length, bool) or not isinstance(length, int) or length < 1 or length > 64:
        raise ValueError("length must be an integer between 1 and 64.")
    joined = sep.join(str(p) for p in parts)
    return hashlib.sha256(joined.encode("utf-8")).hexdigest()[:length]
