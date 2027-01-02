"""Shared synthetic test builders (PDF/XLSX files, ledger rows, keys, fake MCP sessions).

Import directly in test modules (``from factories import build_minimal_pdf``); ``pyproject.toml``
adds ``tests`` to pytest's ``pythonpath``. Every builder produces anonymized, synthetic data only.
"""

from __future__ import annotations

import zipfile
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from datetime import UTC, date, datetime
from datetime import tzinfo as TzInfo
from pathlib import Path
from typing import Any
from xml.sax import saxutils

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from financial_planner.db.repository import LedgerRepository

# ── Files ─────────────────────────────────────────────────────────────────


def build_minimal_pdf(lines: list[str]) -> bytes:
    """Return a valid single-page PDF 1.4 with one Helvetica text line per entry, readable by pdfplumber."""
    stream_lines = ["BT", "/F1 11 Tf", "50 760 Td", "15 TL"]
    for idx, line in enumerate(lines):
        escaped = line.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
        stream_lines.append(f"({escaped}) Tj" if idx == 0 else f"T* ({escaped}) Tj")
    stream_lines.append("ET")
    stream_bytes = "\n".join(stream_lines).encode("cp1252")
    objects = [
        b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n",
        b"2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n",
        (
            b"3 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            b"/Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>\nendobj\n"
        ),
        b"4 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>\nendobj\n",
        (
            f"5 0 obj\n<< /Length {len(stream_bytes)} >>\nstream\n".encode("ascii")
            + stream_bytes
            + b"\nendstream\nendobj\n"
        ),
    ]
    buf = bytearray(b"%PDF-1.4\n")
    offsets: list[int] = [0]
    for obj in objects:
        offsets.append(len(buf))
        buf.extend(obj)
    xref_pos = len(buf)
    buf.extend(f"xref\n0 {len(objects) + 1}\n".encode("ascii"))
    buf.extend(b"0000000000 65535 f \n")
    for off in offsets[1:]:
        buf.extend(f"{off:010d} 00000 n \n".encode("ascii"))
    buf.extend(f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode("ascii"))
    return bytes(buf)


def _xlsx_col_name(idx: int) -> str:
    out = ""
    n = idx + 1
    while n > 0:
        n, rem = divmod(n - 1, 26)
        out = chr(ord("A") + rem) + out
    return out


def write_minimal_xlsx(path: Path, sheet_name: str, rows: list[list[str]]) -> None:
    """Write a minimal valid OOXML ``.xlsx`` (single sheet, inline-string cells) to ``path``."""
    row_xml_parts: list[str] = []
    for r_idx, row in enumerate(rows, start=1):
        cells = []
        for c_idx, raw_val in enumerate(row):
            ref = f"{_xlsx_col_name(c_idx)}{r_idx}"
            cells.append(f'<c r="{ref}" t="inlineStr"><is><t>{saxutils.escape(raw_val)}</t></is></c>')
        row_xml_parts.append(f'<row r="{r_idx}">{"".join(cells)}</row>')
    ws_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        f"<sheetData>{''.join(row_xml_parts)}</sheetData>"
        "</worksheet>"
    )
    wb_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        f'<sheets><sheet name={saxutils.quoteattr(sheet_name)} sheetId="1" r:id="rId1"/></sheets>'
        "</workbook>"
    )
    rels_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
        'Target="worksheets/sheet1.xml"/>'
        "</Relationships>"
    )
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("xl/workbook.xml", wb_xml)
        zf.writestr("xl/_rels/workbook.xml.rels", rels_xml)
        zf.writestr("xl/worksheets/sheet1.xml", ws_xml)


# ── Keys ──────────────────────────────────────────────────────────────────


def generate_ephemeral_rsa_keypair() -> tuple[str, str]:
    """Return a throwaway in-memory 2048-bit RSA ``(private_pkcs8_pem, public_spki_pem)`` pair."""
    priv = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    priv_pem = priv.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("ascii")
    pub_pem = (
        priv.public_key()
        .public_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PublicFormat.SubjectPublicKeyInfo,
        )
        .decode("ascii")
    )
    return priv_pem, pub_pem


# ── Ledger rows ───────────────────────────────────────────────────────────


def make_institution(
    repo: LedgerRepository,
    inst_id: str = "test_inst",
    *,
    name: str | None = None,
    connector_type: str = "manual",
    country_group: str = "US",
    **extra: Any,
) -> dict[str, Any]:
    """Upsert a synthetic institution row and return the dict that was written."""
    data: dict[str, Any] = {
        "id": inst_id,
        "name": inst_id.replace("_", " ").title() if name is None else name,
        "connector_type": connector_type,
        "country_group": country_group,
        **extra,
    }
    repo.upsert_institution(data)
    return data


def make_account(
    repo: LedgerRepository,
    account_id: str = "test_acct",
    *,
    institution_id: str = "test_inst",
    name: str | None = None,
    account_type: str = "taxable",
    tax_bucket: str = "taxable",
    currency: str = "USD",
    balance_local: float = 0.0,
    **extra: Any,
) -> dict[str, Any]:
    """Upsert a synthetic account row (its institution must exist) and return the dict that was written."""
    data: dict[str, Any] = {
        "id": account_id,
        "institution_id": institution_id,
        "name": account_id.replace("_", " ").title() if name is None else name,
        "account_type": account_type,
        "tax_bucket": tax_bucket,
        "currency": currency,
        "balance_local": balance_local,
        **extra,
    }
    repo.upsert_account(data)
    return data


# ── Fake MCP sessions ─────────────────────────────────────────────────────


class FakeMcpSession:
    """In-memory MCP session: lists ``tools`` and answers ``call_tool`` from ``responses`` or ``handler``.

    Every call is recorded in ``calls`` as ``(name, arguments)``.
    """

    def __init__(
        self,
        tools: list[str],
        responses: dict[str, Any] | None = None,
        *,
        handler: Callable[[str, dict[str, Any]], Any] | None = None,
    ) -> None:
        if responses is not None and handler is not None:
            raise ValueError("Pass either 'responses' or 'handler', not both.")
        self._tools = list(tools)
        self._responses = dict(responses or {})
        self._handler = handler
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def list_tools(self) -> list[str]:
        return list(self._tools)

    async def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> Any:
        args = dict(arguments or {})
        self.calls.append((name, args))
        if self._handler is not None:
            return self._handler(name, args)
        return self._responses.get(name, {})


class FakeSchemaMcpSession(FakeMcpSession):
    """:class:`FakeMcpSession` that also exposes ``list_tool_definitions`` (tool input schemas).

    Kept as a subclass because the read-only client switches to schema-aware argument
    handling only when the session has ``list_tool_definitions``.
    """

    def __init__(
        self,
        tool_defs: list[tuple[str, dict[str, Any]]],
        handler: Callable[[str, dict[str, Any]], Any],
    ) -> None:
        super().__init__([name for name, _ in tool_defs], handler=handler)
        self._tool_defs = list(tool_defs)

    async def list_tool_definitions(self) -> list[tuple[str, dict[str, Any]]]:
        return list(self._tool_defs)


def make_mcp_factory(
    session: FakeMcpSession,
    *,
    seen_headers: list[dict[str, str]] | None = None,
    seen_urls: list[str] | None = None,
) -> Callable[[str, dict[str, str]], AbstractAsyncContextManager[FakeMcpSession]]:
    """Return a ``session_factory(url, headers)`` that yields ``session``, optionally recording headers/URLs."""

    @asynccontextmanager
    async def _factory(url: str, headers: dict[str, str]) -> AsyncIterator[FakeMcpSession]:
        if seen_urls is not None:
            seen_urls.append(url)
        if seen_headers is not None:
            seen_headers.append(dict(headers))
        yield session

    return _factory


# ── Clocks ────────────────────────────────────────────────────────────────


def freeze_utc_date(monkeypatch: pytest.MonkeyPatch, target: date) -> None:
    """Freeze ``financial_planner.util.dates.datetime.now(UTC)`` to midday UTC on ``target``.

    Subclasses ``datetime`` so ``fromisoformat``, ``strptime``, and ``isinstance(..., datetime)``
    checks (e.g., inside ``parse_iso_utc``) remain intact.
    """
    import financial_planner.util.dates as dates_mod

    class _FixedUtcDatetime(datetime):
        @classmethod
        def now(cls, tz: TzInfo | None = None) -> _FixedUtcDatetime:
            base = cls(target.year, target.month, target.day, 12, 0, tzinfo=UTC)
            if tz is None:
                return base.replace(tzinfo=None)
            return base if tz is UTC else base.astimezone(tz)

    monkeypatch.setattr(dates_mod, "datetime", _FixedUtcDatetime)
