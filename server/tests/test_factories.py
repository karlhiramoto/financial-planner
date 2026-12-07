"""Smoke tests for the shared `conftest.py` fixtures and `factories.py` builders."""

from __future__ import annotations

import io
import zipfile
from pathlib import Path

import pdfplumber
from cryptography.hazmat.primitives import serialization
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

from financial_planner.db.repository import LedgerRepository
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
    """The workbook names the sheet and stores XML-escaped inline strings at A1-style refs past column Z."""
    target = tmp_path / "book.xlsx"
    write_minimal_xlsx(target, "Pos & Cash", [["Ticker", "Qty"], ["A<B", "1"], ["x"] * 27])
    with zipfile.ZipFile(target) as zf:
        assert 'name="Pos &amp; Cash"' in zf.read("xl/workbook.xml").decode()
        sheet = zf.read("xl/worksheets/sheet1.xml").decode()
    assert '<c r="A2" t="inlineStr"><is><t>A&lt;B</t></is></c>' in sheet
    assert 'r="AA3"' in sheet


def test_generate_ephemeral_rsa_keypair_round_trips() -> None:
    """The PEM pair loads and the public key matches the private key."""
    priv_pem, pub_pem = generate_ephemeral_rsa_keypair()
    priv = serialization.load_pem_private_key(priv_pem.encode(), password=None)
    pub = serialization.load_pem_public_key(pub_pem.encode())
    assert priv.public_key().public_numbers() == pub.public_numbers()  # type: ignore[union-attr]


def test_make_institution_and_account_write_rows(ledger_repo: LedgerRepository) -> None:
    """Factories upsert rows with sensible defaults that callers can override."""
    make_institution(ledger_repo, "syn_broker", country_group="EU")
    make_account(
        ledger_repo,
        "syn_ira",
        institution_id="syn_broker",
        account_type="traditional_ira",
        tax_bucket="tax_deferred",
        balance_local=10.5,
    )
    inst = ledger_repo.get_institution("syn_broker")
    assert inst is not None and inst["country_group"] == "EU" and inst["name"] == "Syn Broker"
    accounts = {a["id"]: a for a in ledger_repo.list_accounts(active_only=True)}
    assert accounts["syn_ira"]["account_type"] == "traditional_ira"
    assert accounts["syn_ira"]["balance_local"] == 10.5


def test_conftest_fixtures_are_isolated(
    ledger_repo: LedgerRepository, memory_secrets: MemorySecretStore, live_app, demo_app
) -> None:
    """Fixtures provide an empty ledger, an in-memory secret store, and live/demo servers."""
    assert ledger_repo.list_accounts(active_only=False) == []
    memory_secrets.set_secret("syn_inst", "token", "synthetic")
    assert memory_secrets.get_secret("syn_inst", "token") == "synthetic"
    _, live_runtime = live_app
    _, demo_runtime = demo_app
    assert live_runtime.live_secrets is memory_secrets
    assert demo_runtime.repo.list_accounts(active_only=True)


async def test_fake_mcp_sessions_record_calls_and_headers() -> None:
    """The plain session answers from `responses`; the schema session exposes definitions and a handler."""
    plain = FakeMcpSession(["get_positions"], {"get_positions": {"positions": []}})
    seen: list[dict[str, str]] = []
    async with make_mcp_factory(plain, seen_headers=seen)("https://mcp.example.invalid", {"X-Test": "1"}) as session:
        assert await session.list_tools() == ["get_positions"]
        assert await session.call_tool("get_positions", {"a": 1}) == {"positions": []}
        assert await session.call_tool("unknown") == {}
    assert plain.calls == [("get_positions", {"a": 1}), ("unknown", {})]
    assert seen == [{"X-Test": "1"}]
    assert not hasattr(plain, "list_tool_definitions")

    schema = FakeSchemaMcpSession([("get_accounts", {"type": "object"})], lambda name, args: {"tool": name, **args})
    assert await schema.list_tool_definitions() == [("get_accounts", {"type": "object"})]
    assert await schema.call_tool("get_accounts", {"x": 2}) == {"tool": "get_accounts", "x": 2}
    assert schema.calls == [("get_accounts", {"x": 2})]
