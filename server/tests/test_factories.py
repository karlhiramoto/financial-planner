"""Smoke tests for the shared `conftest.py` fixtures and `factories.py` builders."""

from __future__ import annotations

import io
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

import pdfplumber
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from factories import (
    FakeMcpSession,
    FakeSchemaMcpSession,
    build_minimal_pdf,
    generate_ephemeral_rsa_keypair,
    make_account,
    make_institution,
    make_mcp_factory,
    write_minimal_xlsx,
)
from fastmcp import FastMCP

from financial_planner.db.repository import LedgerRepository
from financial_planner.main import AppRuntime
from financial_planner.secrets import MemorySecretStore


def test_build_minimal_pdf_is_readable_by_pdfplumber() -> None:
    """Every input line (including PDF-escaped characters) comes back from pdfplumber text extraction."""
    pdf_bytes = build_minimal_pdf(["Synthetic Statement", "Balance (USD) 1,234.56", r"Path C:\demo"])
    assert pdf_bytes.startswith(b"%PDF-1.4") and pdf_bytes.rstrip().endswith(b"%%EOF")
    with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
        text = pdf.pages[0].extract_text() or ""
    assert "Synthetic Statement" in text
    assert "Balance (USD) 1,234.56" in text
    assert r"Path C:\demo" in text


def test_write_minimal_xlsx_has_escaped_inline_strings(tmp_path: Path) -> None:
    """The workbook names the sheet (escaping quotes/ampersands) and stores XML-escaped inline strings past col Z."""
    target = tmp_path / "book.xlsx"
    sheet_title = 'Pos & "Cash"'
    write_minimal_xlsx(target, sheet_title, [["Ticker", "Qty"], ["A<B", "1"], ["x"] * 27])
    with zipfile.ZipFile(target) as zf:
        wb_root = ET.fromstring(zf.read("xl/workbook.xml"))  # noqa: S314
        ET.fromstring(zf.read("xl/_rels/workbook.xml.rels"))  # noqa: S314
        sheet_xml = zf.read("xl/worksheets/sheet1.xml").decode()
        sheet_root = ET.fromstring(sheet_xml)  # noqa: S314
    ns = {"x": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
    sheet_el = wb_root.find(".//x:sheet", ns)
    assert sheet_el is not None and sheet_el.attrib["name"] == sheet_title
    cells = {c.attrib["r"]: "".join(c.itertext()) for c in sheet_root.findall(".//x:c", ns)}
    assert cells["A2"] == "A<B"
    assert '<c r="A2" t="inlineStr"><is><t>A&lt;B</t></is></c>' in sheet_xml
    assert cells["AA3"] == "x"


def test_generate_ephemeral_rsa_keypair_round_trips() -> None:
    """The PEM pair loads and the public key matches the private key."""
    priv_pem, pub_pem = generate_ephemeral_rsa_keypair()
    priv = serialization.load_pem_private_key(priv_pem.encode(), password=None)
    pub = serialization.load_pem_public_key(pub_pem.encode())
    assert isinstance(priv, rsa.RSAPrivateKey)
    assert isinstance(pub, rsa.RSAPublicKey)
    assert priv.public_key().public_numbers() == pub.public_numbers()


def test_make_institution_and_account_write_rows(ledger_repo: LedgerRepository) -> None:
    """Factories upsert rows with sensible defaults, preserve explicit empty names, and forward extras."""
    written_inst = make_institution(ledger_repo, "syn_broker", country_group="EU", enabled=False)
    assert written_inst["id"] == "syn_broker" and written_inst["name"] == "Syn Broker"
    make_institution(ledger_repo, "blank_inst", name="")
    written_acct = make_account(
        ledger_repo,
        "syn_ira",
        institution_id="syn_broker",
        account_type="traditional_ira",
        tax_bucket="tax_deferred",
        balance_local=10.5,
    )
    assert written_acct["id"] == "syn_ira" and written_acct["name"] == "Syn Ira"
    make_account(ledger_repo, "blank_acct", institution_id="blank_inst", name="")

    inst = ledger_repo.get_institution("syn_broker")
    assert inst is not None and inst["country_group"] == "EU" and inst["name"] == "Syn Broker"
    assert inst["enabled"] is False
    blank_inst = ledger_repo.get_institution("blank_inst")
    assert blank_inst is not None and blank_inst["name"] == ""
    accounts = {a["id"]: a for a in ledger_repo.list_accounts(active_only=True)}
    assert accounts["syn_ira"]["account_type"] == "traditional_ira"
    assert accounts["syn_ira"]["balance_local"] == 10.5
    assert accounts["blank_acct"]["name"] == ""


def test_conftest_fixtures_are_isolated(
    ledger_repo: LedgerRepository,
    memory_secrets: MemorySecretStore,
    live_app: tuple[FastMCP, AppRuntime],
    demo_app: tuple[FastMCP, AppRuntime],
) -> None:
    """Fixtures use isolated DBs/data dirs and keep demo secrets isolated from live_app/memory_secrets."""
    _, live_runtime = live_app
    _, demo_runtime = demo_app

    assert ledger_repo.list_institutions() == []
    assert ledger_repo.list_accounts(active_only=False) == []
    assert ledger_repo.list_allocation_targets() == []
    assert ledger_repo.db_path != live_runtime.live_repo.db_path
    assert live_runtime.data_dir != demo_runtime.data_dir

    make_institution(ledger_repo, "only_in_ledger")
    assert live_runtime.repo.get_institution("only_in_ledger") is None
    assert demo_runtime.repo.get_institution("only_in_ledger") is None

    memory_secrets.set_secret("syn_inst", "token", "synthetic")
    assert live_runtime.live_secrets is memory_secrets
    assert live_runtime.secrets.get_secret("syn_inst", "token") == "synthetic"
    assert demo_runtime.secrets is not memory_secrets
    assert demo_runtime.secrets.get_secret("syn_inst", "token") is None
    assert demo_runtime.repo.list_accounts(active_only=True)


async def test_fake_mcp_sessions_record_calls_and_headers() -> None:
    """The plain session answers from `responses`; the schema session exposes definitions and a handler."""
    with pytest.raises(ValueError, match="not both"):
        FakeMcpSession(["get_positions"], {"get_positions": {}}, handler=lambda name, args: {})

    plain = FakeMcpSession(["get_positions"], {"get_positions": {"positions": []}})
    seen: list[dict[str, str]] = []
    seen_urls: list[str] = []
    async with make_mcp_factory(plain, seen_headers=seen, seen_urls=seen_urls)(
        "https://mcp.example.invalid", {"X-Test": "1"}
    ) as session:
        assert await session.list_tools() == ["get_positions"]
        assert await session.call_tool("get_positions", {"a": 1}) == {"positions": []}
        assert await session.call_tool("unknown") == {}
    assert plain.calls == [("get_positions", {"a": 1}), ("unknown", {})]
    assert seen == [{"X-Test": "1"}]
    assert seen_urls == ["https://mcp.example.invalid"]
    assert not hasattr(plain, "list_tool_definitions")

    schema = FakeSchemaMcpSession([("get_accounts", {"type": "object"})], lambda name, args: {"tool": name, **args})
    assert await schema.list_tool_definitions() == [("get_accounts", {"type": "object"})]
    assert await schema.call_tool("get_accounts", {"x": 2}) == {"tool": "get_accounts", "x": 2}
    assert schema.calls == [("get_accounts", {"x": 2})]
