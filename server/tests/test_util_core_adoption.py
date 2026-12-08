"""Adoption and anti-tautology checks for shared `util` helpers in parsers, backup, repository, main and `tools/`."""

from __future__ import annotations

import inspect
import re
from collections.abc import Callable
from typing import Any

import pytest
from fastmcp import FastMCP

from financial_planner import backup
from financial_planner.connectors.statement_parsers import (
    _common,
    appfolio_pdf,
    broker_csv_ofx,
    clicktrade_xlsx,
    guideline,
    mortgage_tax_pdf,
    property_statements,
    propertyware_pdf,
    registry,
)
from financial_planner.db import repository
from financial_planner.db.repository import LedgerRepository
from financial_planner.main import AppRuntime
from financial_planner.tools import dashboard as dashboard_tools
from financial_planner.tools import institutions as institutions_tools
from financial_planner.tools import real_estate as real_estate_tools
from financial_planner.util.currency import DEFAULT_FX_USD_PER_EUR, SUPPORTED_DISPLAY_CURRENCIES
from financial_planner.util.dates import ISO_DATE_RE
from financial_planner.util.text import CONTROL_CHAR_RE, EIN_RE, PII_LONG_DIGITS_RE, SSN_RE, sha256_file


@pytest.mark.parametrize(
    ("module", "attr", "expected"),
    [
        pytest.param(broker_csv_ofx, "_CONTROL_CHAR_RE", CONTROL_CHAR_RE, id="broker_csv_ofx-control-char"),
        pytest.param(backup, "BACKUP_CONTROL_CHAR_RE", CONTROL_CHAR_RE, id="backup-control-char"),
        pytest.param(repository, "_CONTROL_CHAR_RE", CONTROL_CHAR_RE, id="repository-control-char"),
        pytest.param(dashboard_tools, "CONTROL_CHAR_RE", CONTROL_CHAR_RE, id="dashboard-tools-control-char"),
        pytest.param(property_statements, "_PII_SSN_RE", SSN_RE, id="property_statements-ssn"),
        pytest.param(property_statements, "_PII_EIN_RE", EIN_RE, id="property_statements-ein"),
        pytest.param(property_statements, "_PII_LONG_DIGITS_RE", PII_LONG_DIGITS_RE, id="property_statements-long-digits"),
        pytest.param(mortgage_tax_pdf, "SSN_RE", SSN_RE, id="mortgage_tax_pdf-ssn"),
        pytest.param(mortgage_tax_pdf, "EIN_RE", EIN_RE, id="mortgage_tax_pdf-ein"),
        pytest.param(mortgage_tax_pdf, "PII_LONG_DIGITS_RE", PII_LONG_DIGITS_RE, id="mortgage_tax_pdf-long-digits"),
        pytest.param(backup, "_sha256_file", sha256_file, id="backup-sha256-file"),
        pytest.param(_common, "ISO_DATE_RE", ISO_DATE_RE, id="common-iso-date"),
        pytest.param(broker_csv_ofx, "ISO_DATE_RE", ISO_DATE_RE, id="broker_csv_ofx-iso-date"),
        pytest.param(clicktrade_xlsx, "ISO_DATE_RE", ISO_DATE_RE, id="clicktrade_xlsx-iso-date"),
        pytest.param(property_statements, "ISO_DATE_RE", ISO_DATE_RE, id="property_statements-iso-date"),
        pytest.param(mortgage_tax_pdf, "ISO_DATE_RE", ISO_DATE_RE, id="mortgage_tax_pdf-iso-date"),
        pytest.param(repository, "ISO_DATE_RE", ISO_DATE_RE, id="repository-iso-date"),
        pytest.param(real_estate_tools, "ISO_DATE_RE", ISO_DATE_RE, id="real-estate-tools-iso-date"),
        pytest.param(real_estate_tools, "CONTROL_CHAR_RE", CONTROL_CHAR_RE, id="real-estate-tools-control-char"),
        pytest.param(
            real_estate_tools,
            "SUPPORTED_DISPLAY_CURRENCIES",
            SUPPORTED_DISPLAY_CURRENCIES,
            id="real-estate-tools-display-currencies",
        ),
        pytest.param(institutions_tools, "CONTROL_CHAR_RE", CONTROL_CHAR_RE, id="institutions-tools-control-char"),
        pytest.param(
            institutions_tools,
            "SUPPORTED_DISPLAY_CURRENCIES",
            SUPPORTED_DISPLAY_CURRENCIES,
            id="institutions-tools-display-currencies",
        ),
        pytest.param(repository, "DEFAULT_FX_USD_PER_EUR", DEFAULT_FX_USD_PER_EUR, id="repository-default-fx"),
        pytest.param(
            dashboard_tools,
            "SUPPORTED_DISPLAY_CURRENCIES",
            SUPPORTED_DISPLAY_CURRENCIES,
            id="dashboard-tools-display-currencies",
        ),
    ],
)
def test_core_modules_use_shared_util_helpers(module: object, attr: str, expected: object) -> None:
    """Parsers, backup, repository, main, and `tools/` bind the shared `util` helpers rather than private copies."""
    assert getattr(module, attr) is expected


@pytest.mark.parametrize(
    ("compiled", "expected_pattern"),
    [
        pytest.param(CONTROL_CHAR_RE, r"[\x00-\x1f\x7f-\x9f]", id="control-char"),
        pytest.param(SSN_RE, r"\b\d{3}-\d{2}-\d{4}\b", id="ssn"),
        pytest.param(EIN_RE, r"\b\d{2}-\d{7}\b", id="ein"),
        pytest.param(PII_LONG_DIGITS_RE, r"\b\d{7,}\b", id="pii-long-digits"),
        pytest.param(ISO_DATE_RE, r"\A[0-9]{4}-[0-9]{2}-[0-9]{2}\Z", id="iso-date"),
    ],
)
def test_shared_regex_patterns_are_pinned(compiled: re.Pattern[str], expected_pattern: str) -> None:
    """Anti-tautology pin: shared regex literals and flags stay exact after module copies become aliases."""
    assert compiled.pattern == expected_pattern
    assert compiled.flags == re.UNICODE


@pytest.mark.parametrize(
    ("compiled", "sample", "should_match"),
    [
        pytest.param(CONTROL_CHAR_RE, "\x00", True, id="control-nul"),
        pytest.param(CONTROL_CHAR_RE, "\n", True, id="control-lf"),
        pytest.param(CONTROL_CHAR_RE, "\x1f", True, id="control-c0-end"),
        pytest.param(CONTROL_CHAR_RE, "\x7f", True, id="control-del"),
        pytest.param(CONTROL_CHAR_RE, "\x80", True, id="control-c1-start"),
        pytest.param(CONTROL_CHAR_RE, "\x85", True, id="control-nel"),
        pytest.param(CONTROL_CHAR_RE, "\x9f", True, id="control-c1-end"),
        pytest.param(CONTROL_CHAR_RE, "abc\x07def", True, id="control-embedded-bel"),
        pytest.param(CONTROL_CHAR_RE, "", False, id="control-empty"),
        pytest.param(CONTROL_CHAR_RE, "Plain ASCII 123", False, id="control-plain-ascii"),
        pytest.param(CONTROL_CHAR_RE, "Español ñ é €", False, id="control-latin1-printable"),
        pytest.param(SSN_RE, "123-45-6789", True, id="ssn-exact"),
        pytest.param(SSN_RE, "SSN: 123-45-6789.", True, id="ssn-in-sentence"),
        pytest.param(SSN_RE, "12-3456789", False, id="ssn-rejects-ein"),
        pytest.param(SSN_RE, "123-45-678", False, id="ssn-rejects-short"),
        pytest.param(SSN_RE, "123-45-67890", False, id="ssn-rejects-long"),
        pytest.param(SSN_RE, "A123-45-6789B", False, id="ssn-rejects-embedded-word"),
        pytest.param(SSN_RE, "123456789", False, id="ssn-rejects-unhyphenated"),
        pytest.param(EIN_RE, "12-3456789", True, id="ein-exact"),
        pytest.param(EIN_RE, "EIN 12-3456789,", True, id="ein-in-sentence"),
        pytest.param(EIN_RE, "123-45-6789", False, id="ein-rejects-ssn"),
        pytest.param(EIN_RE, "12-345678", False, id="ein-rejects-6-digit-tail"),
        pytest.param(EIN_RE, "12-34567890", False, id="ein-rejects-8-digit-tail"),
        pytest.param(EIN_RE, "X12-3456789Y", False, id="ein-rejects-embedded-word"),
        pytest.param(PII_LONG_DIGITS_RE, "1234567", True, id="pii-digits-7-exact"),
        pytest.param(PII_LONG_DIGITS_RE, "Account 1234567890.", True, id="pii-digits-10-in-sentence"),
        pytest.param(PII_LONG_DIGITS_RE, "123456", False, id="pii-digits-rejects-6"),
        pytest.param(PII_LONG_DIGITS_RE, "12345", False, id="pii-digits-rejects-5"),
        pytest.param(PII_LONG_DIGITS_RE, "A1234567B", False, id="pii-digits-rejects-embedded-word"),
        pytest.param(PII_LONG_DIGITS_RE, "123-4567", False, id="pii-digits-rejects-hyphenated"),
        pytest.param(ISO_DATE_RE, "2026-02-28", True, id="iso-date-exact"),
        pytest.param(ISO_DATE_RE, "2026-02-28\n", False, id="iso-date-rejects-trailing-newline"),
        pytest.param(ISO_DATE_RE, "2026-02-28T00:00:00", False, id="iso-date-rejects-timestamp"),
        pytest.param(ISO_DATE_RE, "٢٠٢٦-٠٢-٢٨", False, id="iso-date-rejects-unicode-digits"),
        pytest.param(ISO_DATE_RE, "2026-2-28", False, id="iso-date-rejects-unpadded"),
    ],
)
def test_shared_regex_match_and_non_match_behavior(
    compiled: re.Pattern[str],
    sample: str,
    should_match: bool,
) -> None:
    """Shared control-char, PII, and ISO-date regexes match expected inputs and reject boundary non-matches."""
    assert bool(compiled.search(sample)) is should_match


@pytest.mark.parametrize(
    ("raw", "expected_property_scrub", "expected_mortgage_sanitize"),
    [
        pytest.param(
            "Acme 123-45-6789 LLC",
            "Acme [REDACTED-SSN] LLC",
            "Acme LLC",
            id="strips-ssn",
        ),
        pytest.param(
            "Acme 12-3456789 LLC",
            "Acme [REDACTED-TIN] LLC",
            "Acme LLC",
            id="strips-ein",
        ),
        pytest.param(
            "Acme 12345678 LLC",
            "Acme ****5678 LLC",
            "Acme LLC",
            id="strips-7plus-digits",
        ),
        pytest.param(
            "Acme 123456 LLC",
            "Acme 123456 LLC",
            "Acme 123456 LLC",
            id="preserves-6-digit-number",
        ),
    ],
)
def test_parser_pii_helpers_apply_shared_patterns(
    raw: str,
    expected_property_scrub: str,
    expected_mortgage_sanitize: str,
) -> None:
    """Both `property_statements._scrub_pii_text` and `mortgage_tax_pdf._sanitize_entity_name` scrub SSN/EIN/7+ digits."""
    assert property_statements._scrub_pii_text(raw) == expected_property_scrub
    assert mortgage_tax_pdf._sanitize_entity_name(raw) == expected_mortgage_sanitize


@pytest.mark.parametrize(
    "entrypoint",
    [
        pytest.param(registry.dispatch_statement_parser, id="registry"),
        pytest.param(appfolio_pdf.parse_appfolio_owner_pdf, id="appfolio_pdf"),
        pytest.param(clicktrade_xlsx.parse_clicktrade_xlsx, id="clicktrade_xlsx"),
        pytest.param(guideline.parse_guideline_statement_pdf, id="guideline"),
        pytest.param(mortgage_tax_pdf.parse_mortgage_or_tax_pdf, id="mortgage_tax_pdf"),
        pytest.param(propertyware_pdf.parse_propertyware_owner_pdf, id="propertyware_pdf"),
    ],
)
def test_parser_entrypoints_default_to_shared_fx_fallback(entrypoint: Callable[..., Any]) -> None:
    """Statement-parser entrypoints bind `fx_usd_per_eur` default to `DEFAULT_FX_USD_PER_EUR`."""
    default_fx = inspect.signature(entrypoint).parameters["fx_usd_per_eur"].default
    assert default_fx == DEFAULT_FX_USD_PER_EUR


@pytest.mark.parametrize(
    ("base_ccy", "quote_ccy", "expected_rate"),
    [
        pytest.param("EUR", "USD", DEFAULT_FX_USD_PER_EUR, id="eur-to-usd"),
        pytest.param("USD", "EUR", 1.0 / DEFAULT_FX_USD_PER_EUR, id="usd-to-eur"),
    ],
)
def test_repository_fx_fallback_uses_shared_default(
    ledger_repo: LedgerRepository,
    base_ccy: str,
    quote_ccy: str,
    expected_rate: float,
) -> None:
    """`LedgerRepository.get_latest_fx_rate` falls back to `DEFAULT_FX_USD_PER_EUR` when no FX rows exist."""
    rate, as_of = ledger_repo.get_latest_fx_rate(base_ccy, quote_ccy)
    assert rate == pytest.approx(expected_rate)
    assert as_of == "fallback"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        pytest.param("2026-02-28", "2026-02-28", id="ascii-iso-date"),
        pytest.param("٢٠٢٦-٠٢-٢٨", None, id="rejects-unicode-digits"),
    ],
)
def test_parser_date_helpers_enforce_ascii_iso_date(raw: str, expected: str | None) -> None:
    """Adopting `util.dates.ISO_DATE_RE` prevents non-ASCII Unicode digits from passing parser date checks."""
    assert mortgage_tax_pdf._parse_human_date(raw) == expected
    assert broker_csv_ofx._parse_valid_tx_date(raw, day_first=False) == expected


def test_repository_property_ledger_entry_rejects_unicode_digits_via_iso_date_re(
    ledger_repo: LedgerRepository,
) -> None:
    """`upsert_property_ledger_entry` rejects non-ASCII digit dates at the `ISO_DATE_RE` shape guard."""
    with pytest.raises(ValueError, match="entry_date must be YYYY-MM-DD"):
        ledger_repo.upsert_property_ledger_entry(
            {
                "property_id": "prop_1",
                "entry_date": "٢٠٢٦-٠٢-٢٨",
                "entry_type": "hoa_dues",
                "amount_total": 100.0,
            }
        )


@pytest.mark.parametrize(
    ("tool_name", "args", "expected_err"),
    [
        pytest.param(
            "app_upsert_property",
            {"payload": {"id": "prop_ctrl", "name": "Demo\x07Home"}},
            "Property name cannot contain control characters.",
            id="real-estate-opt-text-control-char",
        ),
        pytest.param(
            "app_upsert_property",
            {"payload": {"id": "prop_date", "name": "Demo Home", "valuation_as_of": "٢٠٢٦-٠٢-٢٨"}},
            "valuation_as_of must be YYYY-MM-DD.",
            id="real-estate-opt-iso-date-unicode-digits",
        ),
        pytest.param(
            "app_set_ticker_category",
            {"ticker": "VTI\x85", "category": "US Equity"},
            "ticker cannot contain control characters.",
            id="main-ticker-control-char",
        ),
        pytest.param(
            "app_save_profile_settings",
            {
                "section": "allocation_targets",
                "payload": {
                    "targets": [
                        {
                            "category": "US Equity",
                            "target_pct": 100.0,
                            "preferred_ticker": "VTI\x00",
                        }
                    ]
                },
            },
            "preferred_ticker cannot contain control characters.",
            id="main-preferred-ticker-control-char",
        ),
        pytest.param(
            "app_add_institution",
            {
                "payload": {
                    "id": "ibkr_ctrl",
                    "name": "IBKR Demo",
                    "connector_type": "ibkr_flex",
                    "config": {"query_id": "12345\x9f"},
                }
            },
            "query_id must be a non-empty string (<= 64 chars, no control characters).",
            id="institutions-query-id-control-char",
        ),
    ],
)
async def test_main_validation_guards_use_shared_patterns(
    live_app: tuple[FastMCP, AppRuntime],
    tool_name: str,
    args: dict[str, Any],
    expected_err: str,
) -> None:
    """`main.py` and `tools/` app-tool validators enforce `CONTROL_CHAR_RE` (C0/DEL/C1) and strict ASCII `ISO_DATE_RE`."""
    mcp, _ = live_app
    with pytest.raises(Exception, match=re.escape(expected_err)):
        await mcp.call_tool(tool_name, args)
