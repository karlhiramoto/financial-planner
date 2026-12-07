"""Unit, parity and property tests for `financial_planner.util.text` masking, PII-pattern and hashing helpers."""

from __future__ import annotations

import hashlib
import re
from pathlib import Path
from typing import Any

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from financial_planner import backup
from financial_planner.connectors import (
    asset_classification,
    enable_banking,
    gdrive_statements,
    plaid,
    robinhood,
    sheets_bootstrap,
    simplefin,
    teller,
)
from financial_planner.connectors.statement_parsers import broker_csv_ofx, property_statements
from financial_planner.db import repository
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

PROP_SETTINGS = settings(max_examples=150, deadline=None)
HEX_RE = re.compile(r"\A[0-9a-f]+\Z")


def test_shared_patterns_match_existing_copies() -> None:
    """The shared regexes are byte-identical to every module copy they will replace."""
    for copy_re in (
        backup.BACKUP_CONTROL_CHAR_RE,
        asset_classification._CONTROL_CHAR_RE,
        enable_banking.CONTROL_CHAR_RE,
        plaid.CONTROL_CHAR_RE,
        robinhood.CONTROL_CHAR_RE,
        sheets_bootstrap._CONTROL_CHAR_RE,
        broker_csv_ofx._CONTROL_CHAR_RE,
        repository._CONTROL_CHAR_RE,
    ):
        assert CONTROL_CHAR_RE.pattern == copy_re.pattern
    assert LONG_DIGITS_RE.pattern == plaid.LONG_DIGITS_RE.pattern
    assert LONG_DIGITS_RE.pattern == simplefin.LONG_DIGITS_RE.pattern
    assert LONG_DIGITS_RE.pattern == teller.LONG_DIGITS_RE.pattern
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
def test_mask_digits_matches_connector_copies(text: str) -> None:
    """`mask_digits` keeps only the last four digits of 6+ digit runs across all connector copies."""
    actual = mask_digits(text)
    assert actual == plaid._mask_digits(text)
    assert actual == simplefin._mask_digits(text)
    assert actual == teller._mask_digits(text)
    assert mask_digits("acct 12345678") == "acct ****5678"


def test_sha256_file_matches_source_copies_and_hashlib(tmp_path: Path) -> None:
    """Streaming SHA-256 equals one-shot hashlib, gdrive and backup copies, including across chunk boundaries."""
    payload = b"synthetic statement bytes\n" * 10_000
    target = tmp_path / "sample.bin"
    target.write_bytes(payload)
    expected = hashlib.sha256(payload).hexdigest()
    assert sha256_file(target) == expected
    assert sha256_file(target, chunk_size=7) == expected
    assert sha256_file(target) == gdrive_statements.sha256_file(target)
    assert sha256_file(target) == backup._sha256_file(target)


@pytest.mark.parametrize("bad_chunk_size", [0, -1, -65536, False, True, 1.5, "65536"])
def test_sha256_file_rejects_invalid_chunk_size(tmp_path: Path, bad_chunk_size: Any) -> None:
    """Non-positive, boolean or non-int `chunk_size` raises `ValueError` instead of returning empty-file hash."""
    target = tmp_path / "nonempty.bin"
    target.write_bytes(b"non-empty payload")
    with pytest.raises(ValueError, match="chunk_size must be a positive integer"):
        sha256_file(target, chunk_size=bad_chunk_size)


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


@pytest.mark.parametrize("length", [0, 65, -1, True, False, 24.0, "24"])
def test_stable_id_rejects_invalid_length(length: Any) -> None:
    """Lengths outside 1..64 or non-int/bool are rejected instead of silently truncating or raising TypeError."""
    with pytest.raises(ValueError, match="length must be an integer between 1 and 64"):
        stable_id("x", length=length)


def test_stable_id_rejects_empty_parts() -> None:
    """Calling `stable_id()` with no parts raises `ValueError` instead of hashing empty string."""
    with pytest.raises(ValueError, match="at least one part"):
        stable_id()


@PROP_SETTINGS
@given(text=st.text(max_size=80))
def test_prop_mask_digits_eliminates_6plus_digit_runs(text: str) -> None:
    """After `mask_digits`, no standalone 6+ digit run remains and output is stripped."""
    out = mask_digits(text)
    assert out == out.strip()
    assert not LONG_DIGITS_RE.search(out)


@PROP_SETTINGS
@given(
    parts=st.lists(st.text(max_size=20), min_size=1, max_size=5),
    length=st.integers(min_value=1, max_value=64),
)
def test_prop_stable_id_is_deterministic_hex_of_exact_length(parts: list[str], length: int) -> None:
    """`stable_id` is deterministic and returns exact `length` lowercase hex characters."""
    first = stable_id(*parts, length=length)
    second = stable_id(*parts, length=length)
    assert first == second
    assert len(first) == length
    assert HEX_RE.match(first)
