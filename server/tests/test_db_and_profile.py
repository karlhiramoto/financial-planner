"""Tests for SQLite repository, private profile.yaml, and secret store."""

from __future__ import annotations

from pathlib import Path

import pytest

from financial_planner.db.repository import LedgerRepository
from financial_planner.demo_seed import seed_demo_data
from financial_planner.profile import load_profile, parse_gdrive_folder_id, save_profile
from financial_planner.secrets import MemorySecretStore


def test_profile_roundtrip_and_drive_url_parsing(tmp_path: Path) -> None:
    profile = load_profile(tmp_path)
    assert profile.base_currency == "USD"
    assert (tmp_path / "profile.yaml").is_file()

    assert parse_gdrive_folder_id("https://drive.google.com/drive/folders/1AbCdEfGhIjKlMnOpQr") == "1AbCdEfGhIjKlMnOpQr"
    assert parse_gdrive_folder_id("DEMO_FOLDER_RENTALS") == "DEMO_FOLDER_RENTALS"
    with pytest.raises(ValueError):
        parse_gdrive_folder_id("not a valid folder!")

    profile.base_currency = "EUR"
    save_profile(tmp_path, profile)
    reloaded = load_profile(tmp_path)
    assert reloaded.base_currency == "EUR"


def test_memory_secret_store_lifecycle() -> None:
    store = MemorySecretStore()
    assert not store.has_secret("ibkr", "token")
    store.set_secret("ibkr", "token", "secret-123")
    assert store.has_secret("ibkr", "token")
    assert store.get_secret("ibkr", "token") == "secret-123"
    store.delete_secret("ibkr", "token")
    assert not store.has_secret("ibkr", "token")


def test_demo_seed_populates_expected_entities(tmp_path: Path) -> None:
    repo = LedgerRepository(tmp_path / "demo.db")
    profile = load_profile(tmp_path)
    counts = seed_demo_data(repo, profile)
    assert counts["institutions"] == 6
    assert counts["holdings"] == 14
    assert counts["properties"] == 3
    assert len(repo.list_latest_holdings(primary_only=True)) == 14
    assert len(repo.list_properties_with_mortgages()) == 3
