"""OFX/QFX and broker/bank CSV parsers must refuse oversized files before reading them into memory.

PDF, XLSX, Guideline and property CSV parsers already cap file size; `parse_ofx_qfx_statement`
and `parse_broker_or_bank_csv` used an unbounded `path.read_text()`. Oversized files now return
`None` (falling through to `needs_review`) instead of being loaded.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from financial_planner.connectors.gdrive_statements import ingest_document_manifest
from financial_planner.connectors.statement_parsers import _common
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


def _ingest(tmp_path: Path, filename: str, body: str, hint: str) -> dict:
    repo = LedgerRepository(tmp_path / "bounded.db")
    repo.upsert_fx_rate("2026-11-01", "EUR", "USD", 1.10, "test")
    imports = tmp_path / "imports"
    imports.mkdir()
    target = imports / filename
    target.write_text(body, encoding="utf-8")
    return ingest_document_manifest(
        repo,
        source="browser_download",
        manifest=[{"local_path": str(target), "filename": filename, "parser_hint": hint}],
        allowed_root=imports,
    )


@pytest.mark.parametrize(
    ("filename", "body", "hint"),
    [("demo_bank.csv", BANK_CSV, "bank_csv_ofx"), ("demo_card.ofx", CARD_OFX, "bank_csv_ofx")],
)
def test_text_statements_within_cap_still_parse(tmp_path: Path, filename: str, body: str, hint: str) -> None:
    res = _ingest(tmp_path, filename, body, hint)
    assert res["parsed"] == 1
    assert res["errors"] == []


@pytest.mark.parametrize(
    ("filename", "body", "hint"),
    [("demo_bank.csv", BANK_CSV, "bank_csv_ofx"), ("demo_card.ofx", CARD_OFX, "bank_csv_ofx")],
)
def test_oversized_text_statements_are_not_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, filename: str, body: str, hint: str
) -> None:
    monkeypatch.setattr(_common, "MAX_TEXT_STATEMENT_BYTES", 32)
    reads: list[Path] = []
    original = Path.read_text

    def tracking_read_text(self: Path, *args: object, **kwargs: object) -> str:
        if self.name == filename:
            reads.append(self)
        return original(self, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(Path, "read_text", tracking_read_text)
    res = _ingest(tmp_path, filename, body, hint)
    assert res["parsed"] == 0
    assert reads == [], "oversized statement must not be read into memory"


def test_read_bounded_text(tmp_path: Path) -> None:
    f = tmp_path / "x.csv"
    f.write_bytes(b"\xef\xbb\xbfa,b\n1,2\n")
    assert _common.read_bounded_text(f, max_bytes=64) == "a,b\n1,2\n"
    assert _common.read_bounded_text(f, max_bytes=4) is None
    assert _common.read_bounded_text(tmp_path / "missing.csv", max_bytes=64) is None
