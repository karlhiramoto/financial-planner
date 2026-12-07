"""Unit and parity tests for `financial_planner.util.text` masking, PII-pattern and hashing helpers."""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from financial_planner.connectors import gdrive_statements, plaid
from financial_planner.connectors.statement_parsers import property_statements
from financial_planner.util.text import (
    CONTROL_CHAR_RE,
    EIN_RE,
    LONG_DIGITS_RE,
    PII_LONG_DIGITS_RE,
    SSN_RE,
    mask_digits,
    sha256_file,
    stable_id,
)


def test_shared_patterns_match_existing_copies() -> None:
    """The shared regexes are byte-identical to the module copies they will replace."""
    assert CONTROL_CHAR_RE.pattern == plaid.CONTROL_CHAR_RE.pattern
    assert LONG_DIGITS_RE.pattern == plaid.LONG_DIGITS_RE.pattern
    assert SSN_RE.pattern == property_statements._PII_SSN_RE.pattern == gdrive_statements._SSN_RE.pattern
    assert EIN_RE.pattern == property_statements._PII_EIN_RE.pattern == gdrive_statements._EIN_RE.pattern
    assert PII_LONG_DIGITS_RE.pattern == property_statements._PII_LONG_DIGITS_RE.pattern


def test_control_char_re_covers_c0_del_and_c1() -> None:
    """C0, DEL and C1 controls match; printable ASCII and Latin-1 letters do not."""
    for ch in ("\x00", "\n", "\x1f", "\x7f", "\x85", "\x9f"):
        assert CONTROL_CHAR_RE.search(ch)
    assert not CONTROL_CHAR_RE.search("Plain text ñ é 123")


@pytest.mark.parametrize(
    "text",
    ["Account 12345678 failed", "short 12345 stays", " 1234567890 and 99999999 ", "no digits", ""],
)
def test_mask_digits_matches_plaid_copy(text: str) -> None:
    """`mask_digits` keeps only the last four digits of 6+ digit runs, like the Plaid copy."""
    assert mask_digits(text) == plaid._mask_digits(text)
    assert mask_digits("acct 12345678") == "acct ****5678"


def test_sha256_file_matches_gdrive_copy_and_hashlib(tmp_path: Path) -> None:
    """Streaming SHA-256 equals one-shot hashlib and the gdrive copy, including across chunk boundaries."""
    payload = b"synthetic statement bytes\n" * 10_000
    target = tmp_path / "sample.bin"
    target.write_bytes(payload)
    expected = hashlib.sha256(payload).hexdigest()
    assert sha256_file(target) == expected
    assert sha256_file(target, chunk_size=7) == expected
    assert sha256_file(target) == gdrive_statements.sha256_file(target)


def test_stable_id_reproduces_inline_hash_pattern() -> None:
    """`stable_id` reproduces existing `sha256(f"a:b:c").hexdigest()[:24]` ledger IDs exactly."""
    broker_prefix, ext_acct, dt, sym, amt, tx_type = "ibkr", "U0000001", "2026-01-02", "VTI", -1234.5, "buy"
    legacy = hashlib.sha256(f"{broker_prefix}:{ext_acct}:{dt}:{sym}:{amt}:{tx_type}".encode()).hexdigest()[:24]
    assert stable_id(broker_prefix, ext_acct, dt, sym, amt, tx_type) == legacy

    legacy_pipe = hashlib.sha256("|".join(["a", "b"]).encode("utf-8")).hexdigest()[:12]
    assert stable_id("a", "b", sep="|", length=12) == legacy_pipe

    none_part = hashlib.sha256(f"x:{None}:1".encode()).hexdigest()[:24]
    assert stable_id("x", None, 1) == none_part
    assert len(stable_id("x", length=64)) == 64


@pytest.mark.parametrize("length", [0, 65, -1])
def test_stable_id_rejects_out_of_range_length(length: int) -> None:
    """Lengths outside 1..64 hex chars are rejected instead of silently truncating."""
    with pytest.raises(ValueError, match="length must be between 1 and 64"):
        stable_id("x", length=length)
