"""Statement parsers, backup and the ledger repository use the shared `util.text` helpers."""

from __future__ import annotations

from financial_planner import backup
from financial_planner.connectors.statement_parsers import broker_csv_ofx, property_statements
from financial_planner.db import repository
from financial_planner.util.text import CONTROL_CHAR_RE, EIN_RE, PII_LONG_DIGITS_RE, SSN_RE, sha256_file


def test_control_char_patterns_are_shared() -> None:
    """Parser, backup and repository control-character guards are the shared pattern object."""
    assert broker_csv_ofx._CONTROL_CHAR_RE is CONTROL_CHAR_RE
    assert backup.BACKUP_CONTROL_CHAR_RE is CONTROL_CHAR_RE
    assert repository._CONTROL_CHAR_RE is CONTROL_CHAR_RE


def test_property_statement_pii_patterns_are_shared() -> None:
    """Property-statement PII scrubbing uses the shared SSN, EIN and 7+ digit patterns."""
    assert property_statements._PII_SSN_RE is SSN_RE
    assert property_statements._PII_EIN_RE is EIN_RE
    assert property_statements._PII_LONG_DIGITS_RE is PII_LONG_DIGITS_RE


def test_backup_hashes_with_shared_helper() -> None:
    """Backup archive verification hashes files with the shared streaming SHA-256 helper."""
    assert backup._sha256_file is sha256_file
