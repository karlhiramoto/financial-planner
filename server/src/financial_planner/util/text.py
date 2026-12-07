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
EIN_RE = re.compile(r"\b\d{2}-\d{7}\b")
PII_LONG_DIGITS_RE = re.compile(r"\b\d{7,}\b")
"""PII patterns shared by statement redaction (``gdrive_statements``, ``property_statements``)."""


def mask_digits(text: str) -> str:
    """Mask every 6+ digit run to ``****`` + its last 4 digits, then strip whitespace.

    Source: ``connectors/plaid.py::_mask_digits``.
    """
    return LONG_DIGITS_RE.sub(lambda m: f"****{m.group(0)[-4:]}", text).strip()


def sha256_file(path: Path, *, chunk_size: int = 65536) -> str:
    """Stream ``path`` through SHA-256 and return the hex digest.

    Source: ``connectors/gdrive_statements.py::sha256_file``.
    """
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
    if length < 1 or length > 64:
        raise ValueError("length must be between 1 and 64.")
    joined = sep.join(str(p) for p in parts)
    return hashlib.sha256(joined.encode("utf-8")).hexdigest()[:length]
