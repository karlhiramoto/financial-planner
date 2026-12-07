"""Bounded text-statement read hardening across OFX/QFX, broker/bank, Guideline, and property CSVs.

Verifies `statement_parsers._common.read_bounded_text` (exact byte/UTF-8 boundaries, `max_bytes=0`,
negative/bool caps, universal-newline normalization, `S_ISREG` directory/FIFO rejection without
opening, post-open `fstat` and `read(limit + 1)` TOCTOU/growing-file caps), delegation from
`guideline.py` and `property_statements.py`, and zero-PII size-cap notices in `needs_review`.
"""

from __future__ import annotations

import inspect
import os
import stat
from pathlib import Path
from typing import Any

import pytest

from financial_planner.connectors.gdrive_statements import (
    _read_bounded_text_preview,
    extract_pdf_preview,
    ingest_document_manifest,
)
from financial_planner.connectors.statement_parsers import (
    _common,
    guideline,
    property_statements,
)
from financial_planner.db.repository import LedgerRepository

BANK_CSV = "Date,Description,Amount\n2026-11-01,Demo Coffee,-3.50\n2026-11-02,Demo Payroll,1500.00\n"
CARD_OFX = """OFXHEADER:100
DATA:OFXSGML
VERSION:102

<OFX>
<CREDITCARDMSGSRSV1><CCSTMTTRNRS><CCSTMTRS><CURDEF>USD
<CCACCTFROM><ACCTID>0000999911112222</CCACCTFROM>
<BANKTRANLIST>
<STMTTRN><TRNTYPE>DEBIT<DTPOSTED>20261101<TRNAMT>-12.50<FITID>demo-1<NAME>Demo Grocer</STMTTRN>
</BANKTRANLIST>
<LEDGERBAL><BALAMT>-12.50<DTASOF>20261101</LEDGERBAL>
</CCSTMTRS></CCSTMTTRNRS></CREDITCARDMSGSRSV1>
</OFX>
"""


def _prepare_statement(tmp_path: Path, filename: str, body: str) -> tuple[LedgerRepository, Path, Path]:
    repo = LedgerRepository(tmp_path / "bounded.db")
    repo.upsert_fx_rate("2026-11-01", "EUR", "USD", 1.10, "test")
    imports = tmp_path / "imports"
    imports.mkdir()
    target = imports / filename
    target.write_text(body, encoding="utf-8")
    return repo, imports, target


def _fake_stat_result(base: os.stat_result, *, st_mode: int | None = None, st_size: int | None = None) -> os.stat_result:
    """Clone an `os.stat_result` overriding `st_mode` and/or `st_size`."""
    fields = list(base[:10])
    if st_mode is not None:
        fields[stat.ST_MODE] = st_mode
    if st_size is not None:
        fields[stat.ST_SIZE] = st_size
    return os.stat_result(tuple(fields))


@pytest.mark.parametrize(
    ("filename", "body", "hint"),
    [
        ("demo_bank.csv", BANK_CSV, "bank_csv_ofx"),
        ("demo_bank.csv", BANK_CSV, "auto"),
        ("demo_card.ofx", CARD_OFX, "bank_csv_ofx"),
        ("demo_card.ofx", CARD_OFX, "auto"),
        ("demo_card.qfx", CARD_OFX, "bank_csv_ofx"),
        ("demo_card.qfx", CARD_OFX, "auto"),
    ],
)
def test_text_statements_within_cap_still_parse(tmp_path: Path, filename: str, body: str, hint: str) -> None:
    repo, imports, target = _prepare_statement(tmp_path, filename, body)
    res = ingest_document_manifest(
        repo,
        source="browser_download",
        manifest=[{"local_path": str(target), "filename": filename, "parser_hint": hint}],
        allowed_root=imports,
    )
    assert res["parsed"] == 1
    assert res["needs_review_count"] == 0
    assert res["errors"] == []


@pytest.mark.parametrize(
    ("filename", "body", "hint"),
    [
        ("demo_bank.csv", BANK_CSV, "bank_csv_ofx"),
        ("demo_bank.csv", BANK_CSV, "auto"),
        ("demo_card.ofx", CARD_OFX, "bank_csv_ofx"),
        ("demo_card.ofx", CARD_OFX, "auto"),
        ("demo_card.qfx", CARD_OFX, "bank_csv_ofx"),
        ("demo_card.qfx", CARD_OFX, "auto"),
    ],
)
def test_oversized_text_statements_are_not_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, filename: str, body: str, hint: str
) -> None:
    repo, imports, target = _prepare_statement(tmp_path, filename, body)

    # Simulate a download exceeding all text statement size caps without allocating >25 MiB on disk.
    monkeypatch.setattr(_common, "MAX_TEXT_STATEMENT_BYTES", 32)
    monkeypatch.setattr(guideline, "MAX_GUIDELINE_CSV_BYTES", 32)
    monkeypatch.setattr(property_statements, "MAX_CSV_BYTES", 32)

    read_text_calls: list[Path] = []
    open_callers: list[str] = []
    orig_read_text = Path.read_text
    orig_open = Path.open

    def tracking_read_text(self: Path, *args: object, **kwargs: object) -> str:
        if self.name == filename:
            read_text_calls.append(self)
        return orig_read_text(self, *args, **kwargs)  # type: ignore[arg-type]

    def tracking_open(self: Path, *args: object, **kwargs: object) -> Any:
        if self.name == filename:
            frame = inspect.currentframe()
            caller = frame.f_back.f_code.co_name if frame and frame.f_back else "unknown"
            open_callers.append(caller)
        return orig_open(self, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(Path, "read_text", tracking_read_text)
    monkeypatch.setattr(Path, "open", tracking_open)

    res = ingest_document_manifest(
        repo,
        source="browser_download",
        manifest=[{"local_path": str(target), "filename": filename, "parser_hint": hint}],
        allowed_root=imports,
    )

    assert res["parsed"] == 0
    assert res["needs_review_count"] == 1
    assert res["errors"] == []
    assert len(res["needs_review"]) == 1

    expected_notice = "[Text statement skipped: file exceeds 32 bytes limit; split export into smaller date ranges]"
    nr_entry = res["needs_review"][0]
    assert nr_entry["raw_preview_text"] == expected_notice
    assert "Demo Coffee" not in nr_entry["raw_preview_text"]
    assert "Demo Grocer" not in nr_entry["raw_preview_text"]

    doc = repo.get_ingested_document(int(nr_entry["document_id"]))
    assert doc is not None
    assert doc["status"] == "needs_review"
    assert doc["raw_preview_text"] == expected_notice

    assert read_text_calls == [], "oversized statement must never call Path.read_text()"
    assert "read_bounded_text" not in open_callers, "oversized regular file must not be opened in read_bounded_text"
    assert "_read_bounded_text_preview" not in open_callers, "oversized regular file must not be opened for preview"
    assert set(open_callers) <= {"sha256_file", "_read_header_bytes"}, f"unexpected callers opened file: {open_callers}"


def test_read_bounded_text_exact_boundaries(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    payload = b"\xef\xbb\xbfa,b\n1,2\n"
    f = tmp_path / "exact.csv"
    f.write_bytes(payload)

    opens: list[Path] = []
    orig_open = Path.open

    def spy_open(self: Path, *args: object, **kwargs: object) -> Any:
        if self == f:
            opens.append(self)
        return orig_open(self, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(Path, "open", spy_open)

    # Exact byte limit is allowed (`>` not `>=`).
    assert _common.read_bounded_text(f, max_bytes=len(payload)) == "a,b\n1,2\n"
    assert len(opens) == 1

    # One byte below payload size is rejected before opening.
    opens.clear()
    assert _common.read_bounded_text(f, max_bytes=len(payload) - 1) is None
    assert opens == []

    # Missing file returns None cleanly.
    assert _common.read_bounded_text(tmp_path / "missing.csv", max_bytes=64) is None


def test_read_bounded_text_zero_negative_and_bool_limits(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    empty = tmp_path / "empty.csv"
    empty.write_bytes(b"")
    one_byte = tmp_path / "one.csv"
    one_byte.write_bytes(b"x")

    opens: list[Path] = []
    orig_open = Path.open

    def spy_open(self: Path, *args: object, **kwargs: object) -> Any:
        if self in {empty, one_byte}:
            opens.append(self)
        return orig_open(self, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(Path, "open", spy_open)

    # max_bytes=0 allows 0-byte file and rejects 1-byte file without opening.
    assert _common.read_bounded_text(empty, max_bytes=0) == ""
    assert opens == [empty]

    opens.clear()
    assert _common.read_bounded_text(one_byte, max_bytes=0) is None
    assert opens == []

    # Negative and boolean limits always return None without opening any file.
    for bad_limit in (-1, -2, True, False):
        opens.clear()
        assert _common.read_bounded_text(empty, max_bytes=bad_limit) is None
        assert _common.read_bounded_text(one_byte, max_bytes=bad_limit) is None
        assert opens == []

    # Invalid module-level default cap is also rejected cleanly.
    monkeypatch.setattr(_common, "MAX_TEXT_STATEMENT_BYTES", False)
    assert _common.read_bounded_text(empty) is None
    monkeypatch.setattr(_common, "MAX_TEXT_STATEMENT_BYTES", -1)
    assert _common.read_bounded_text(empty) is None


def test_read_bounded_text_universal_newlines_and_multibyte_utf8(tmp_path: Path) -> None:
    # CRLF + standalone CR + LF + UTF-8 BOM must match Path.read_text() universal-newline semantics.
    nl_file = tmp_path / "newlines.csv"
    nl_file.write_bytes(b"\xef\xbb\xbfa,b\r\n1,2\r3,4\n")
    expected = nl_file.read_text(encoding="utf-8-sig", errors="replace")
    assert expected == "a,b\n1,2\n3,4\n"
    assert _common.read_bounded_text(nl_file, max_bytes=len(nl_file.read_bytes())) == expected

    # Multi-byte UTF-8 exact byte boundary: 2-byte 'é' + 3-byte '€'.
    utf8_text = "café,€\n"
    utf8_bytes = utf8_text.encode("utf-8")
    assert len(utf8_bytes) == 10  # 3 ('caf') + 2 ('é') + 1 (',') + 3 ('€') + 1 ('\n')
    utf8_file = tmp_path / "utf8.csv"
    utf8_file.write_bytes(utf8_bytes)

    assert _common.read_bounded_text(utf8_file, max_bytes=len(utf8_bytes)) == utf8_text
    assert _common.read_bounded_text(utf8_file, max_bytes=len(utf8_bytes) - 1) is None
    # Splitting in the middle of 'é' must reject cleanly rather than decode a truncated byte.
    assert _common.read_bounded_text(utf8_file, max_bytes=4) is None


def test_read_bounded_text_rejects_directory_without_opening(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    sub = tmp_path / "folder.csv"
    sub.mkdir()
    opens: list[Path] = []
    orig_open = Path.open

    def spy_open(self: Path, *args: object, **kwargs: object) -> Any:
        if self == sub:
            opens.append(self)
        return orig_open(self, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(Path, "open", spy_open)
    assert _common.read_bounded_text(sub, max_bytes=1024) is None
    assert _read_bounded_text_preview(sub) == "[Text statement skipped: not a regular file]"
    assert extract_pdf_preview(sub) == "[PDF preview skipped: not a regular file]"
    assert opens == []


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="POSIX FIFOs unavailable on this platform")
def test_read_bounded_text_rejects_fifo_without_blocking(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fifo = tmp_path / "pipe.csv"
    os.mkfifo(fifo)

    opens: list[Path] = []
    orig_open = Path.open

    def spy_open(self: Path, *args: object, **kwargs: object) -> Any:
        if self == fifo:
            opens.append(self)
        return orig_open(self, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(Path, "open", spy_open)
    # If S_ISREG were missing, opening a reader-only FIFO would block forever.
    assert _common.read_bounded_text(fifo, max_bytes=1024) is None
    assert _read_bounded_text_preview(fifo) == "[Text statement skipped: not a regular file]"
    assert extract_pdf_preview(fifo) == "[PDF preview skipped: not a regular file]"
    assert opens == []


def test_read_bounded_text_toctou_growing_file_and_fstat_guards(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target = tmp_path / "growing.csv"
    target.write_bytes(b"0123456789ABCDEF")  # 16 bytes on disk
    real_stat = target.stat()

    orig_stat = Path.stat
    orig_fstat = os.fstat
    orig_open = Path.open

    read_sizes: list[int] = []
    opened_fds: set[int] = set()
    fstat_override: dict[str, int] = {"st_mode": real_stat.st_mode, "st_size": 4}

    class _TrackingReader:
        def __init__(self, inner: Any) -> None:
            self._inner = inner
            self._fd = int(inner.fileno())
            opened_fds.add(self._fd)

        def fileno(self) -> int:
            return self._fd

        def read(self, size: int = -1) -> bytes:
            read_sizes.append(size)
            return bytes(self._inner.read(size))

        def __enter__(self) -> _TrackingReader:
            return self

        def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> Any:
            try:
                return self._inner.__exit__(exc_type, exc, tb)
            finally:
                opened_fds.discard(self._fd)

    def fake_stat(self: Path, *args: object, **kwargs: object) -> os.stat_result:
        if self == target:
            # Pre-open stat reports a small 4-byte regular file (stale / TOCTOU).
            return _fake_stat_result(real_stat, st_mode=stat.S_IFREG | 0o600, st_size=4)
        return orig_stat(self, *args, **kwargs)  # type: ignore[arg-type]

    def fake_fstat(fd: int) -> os.stat_result:
        if fd in opened_fds:
            return _fake_stat_result(
                real_stat,
                st_mode=fstat_override["st_mode"],
                st_size=fstat_override["st_size"],
            )
        return orig_fstat(fd)

    def tracking_open(self: Path, *args: object, **kwargs: object) -> Any:
        fh = orig_open(self, *args, **kwargs)  # type: ignore[arg-type]
        if self == target:
            return _TrackingReader(fh)
        return fh

    monkeypatch.setattr(Path, "stat", fake_stat)
    monkeypatch.setattr(os, "fstat", fake_fstat)
    monkeypatch.setattr(Path, "open", tracking_open)

    # 1. Both stat() and fstat() report stale st_size=4, but stream yields 16 bytes with max_bytes=8:
    #    fh.read(limit + 1) stops at 9 bytes and returns None without reading the rest.
    assert _common.read_bounded_text(target, max_bytes=8) is None
    assert read_sizes == [9]

    # 2. Pre-open stat() says 4 bytes, post-open fstat() sees swapped oversized file (16 bytes):
    #    rejected before calling fh.read() at all.
    read_sizes.clear()
    fstat_override["st_mode"] = stat.S_IFREG | 0o600
    fstat_override["st_size"] = 16
    assert _common.read_bounded_text(target, max_bytes=8) is None
    assert read_sizes == []

    # 3. Pre-open stat() says regular file, post-open fstat() sees swapped FIFO:
    #    rejected before calling fh.read() at all.
    read_sizes.clear()
    fstat_override["st_mode"] = stat.S_IFIFO | 0o600
    fstat_override["st_size"] = 0
    assert _common.read_bounded_text(target, max_bytes=8) is None
    assert read_sizes == []


def test_read_bounded_text_preview_default_25mib_notice_and_redaction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "huge.csv"
    target.write_text("Date,Description,Amount\n2026-11-01,SSN 123-45-6789,-10.00\n", encoding="utf-8")

    # Within cap: returns redacted preview snippet.
    normal_preview = _read_bounded_text_preview(target)
    assert "Date,Description,Amount" in normal_preview
    assert "123-45-6789" not in normal_preview
    assert "[REDACTED-SSN]" in normal_preview

    # Exceeding default 25 MiB cap: returns explicit zero-PII cap notice without opening the file.
    real_stat = target.stat()
    orig_stat = Path.stat
    orig_open = Path.open
    opens: list[Path] = []

    def fake_oversized_stat(self: Path, *args: object, **kwargs: object) -> os.stat_result:
        if self == target:
            return _fake_stat_result(
                real_stat,
                st_mode=stat.S_IFREG | 0o600,
                st_size=_common.MAX_TEXT_STATEMENT_BYTES + 1,
            )
        return orig_stat(self, *args, **kwargs)  # type: ignore[arg-type]

    def spy_open(self: Path, *args: object, **kwargs: object) -> Any:
        if self == target:
            opens.append(self)
        return orig_open(self, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(Path, "stat", fake_oversized_stat)
    monkeypatch.setattr(Path, "open", spy_open)

    assert (
        _read_bounded_text_preview(target)
        == "[Text statement skipped: file exceeds 25 MiB limit; split export into smaller date ranges]"
    )
    assert opens == []


def test_guideline_and_property_csv_helpers_delegate_to_read_bounded_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert guideline.MAX_GUIDELINE_CSV_BYTES == 25 * 1024 * 1024
    assert property_statements.MAX_CSV_BYTES == 10 * 1024 * 1024

    payload = b"\xef\xbb\xbfDate,Amount,Notes\r\n2026-11-01,100.00,Demo\r"
    csv_file = tmp_path / "sample.csv"
    csv_file.write_bytes(payload)

    read_text_calls: list[Path] = []
    opens: list[Path] = []
    orig_read_text = Path.read_text
    orig_open = Path.open

    def spy_read_text(self: Path, *args: object, **kwargs: object) -> str:
        read_text_calls.append(self)
        return orig_read_text(self, *args, **kwargs)  # type: ignore[arg-type]

    def spy_open(self: Path, *args: object, **kwargs: object) -> Any:
        if self in {csv_file, tmp_path}:
            opens.append(self)
        return orig_open(self, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(Path, "read_text", spy_read_text)
    monkeypatch.setattr(Path, "open", spy_open)

    # 1. Guideline helper preserves its own MAX_GUIDELINE_CSV_BYTES cap and normalizes newlines.
    monkeypatch.setattr(_common, "MAX_TEXT_STATEMENT_BYTES", 4)
    monkeypatch.setattr(guideline, "MAX_GUIDELINE_CSV_BYTES", len(payload))
    assert guideline._read_bounded_csv_text(csv_file) == "Date,Amount,Notes\n2026-11-01,100.00,Demo\n"

    opens.clear()
    monkeypatch.setattr(guideline, "MAX_GUIDELINE_CSV_BYTES", len(payload) - 1)
    assert guideline._read_bounded_csv_text(csv_file) is None
    assert guideline._read_bounded_csv_text(tmp_path) is None
    assert opens == []

    # 2. Property statements helper preserves its own MAX_CSV_BYTES cap and `(raw, rows, delim)` semantics.
    monkeypatch.setattr(property_statements, "MAX_CSV_BYTES", len(payload))
    loaded = property_statements._read_bounded_csv_lines(csv_file)
    assert loaded is not None
    raw, rows, delim = loaded
    assert raw == "Date,Amount,Notes\n2026-11-01,100.00,Demo\n"
    assert rows == [["Date", "Amount", "Notes"], ["2026-11-01", "100.00", "Demo"]]
    assert delim == ","

    opens.clear()
    monkeypatch.setattr(property_statements, "MAX_CSV_BYTES", len(payload) - 1)
    assert property_statements._read_bounded_csv_lines(csv_file) is None
    assert property_statements._read_bounded_csv_lines(tmp_path) is None
    assert opens == []
    assert read_text_calls == [], "delegated CSV helpers must not fall back to Path.read_text()"
