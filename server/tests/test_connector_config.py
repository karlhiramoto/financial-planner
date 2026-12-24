"""Single source of truth for the institution / connector configuration contract.

`main.py` (compatibility re-exports), `tools/institutions.py`, `tools/real_estate.py`, and
`backup.py` (import/export) all bind the shared objects defined in `financial_planner.connector_config`
instead of keeping private hand-synced copies.
"""

from __future__ import annotations

import pytest

from financial_planner import backup, connector_config, main
from financial_planner.tools import institutions as institutions_tools
from financial_planner.tools import real_estate as real_estate_tools

SHARED_NAMES = (
    "ALLOWED_CONFIG_KEYS_BY_CONNECTOR",
    "ALLOWED_CONNECTOR_TYPES",
    "ALLOWED_PORTAL_PARSER_HINTS",
    "PORTAL_COUNTRY_GROUP_RE",
    "RESERVED_SHARED_CREDENTIAL_SLUGS",
    "SLUG_RE",
)


@pytest.mark.parametrize("name", SHARED_NAMES)
@pytest.mark.parametrize("module", [main, backup], ids=["main", "backup"])
def test_modules_reexport_shared_objects(module: object, name: str) -> None:
    assert getattr(module, name) is getattr(connector_config, name)


@pytest.mark.parametrize(
    ("module", "name"),
    [
        pytest.param(institutions_tools, "ALLOWED_CONFIG_KEYS_BY_CONNECTOR", id="institutions-allowed-config-keys"),
        pytest.param(institutions_tools, "ALLOWED_CONNECTOR_TYPES", id="institutions-allowed-connector-types"),
        pytest.param(
            institutions_tools,
            "CREDENTIAL_FREE_CONNECTOR_TYPES",
            id="institutions-credential-free-connector-types",
        ),
        pytest.param(institutions_tools, "RESERVED_SHARED_CREDENTIAL_SLUGS", id="institutions-reserved-slugs"),
        pytest.param(institutions_tools, "SLUG_RE", id="institutions-slug-re"),
        pytest.param(real_estate_tools, "ALLOWED_PORTAL_PARSER_HINTS", id="real-estate-portal-parser-hints"),
        pytest.param(real_estate_tools, "PORTAL_COUNTRY_GROUP_RE", id="real-estate-portal-country-group-re"),
        pytest.param(real_estate_tools, "SLUG_RE", id="real-estate-slug-re"),
    ],
)
def test_tool_modules_use_shared_connector_config_objects(module: object, name: str) -> None:
    assert getattr(module, name) is getattr(connector_config, name)


@pytest.mark.parametrize(
    "module",
    [main, backup, institutions_tools, real_estate_tools],
    ids=["main", "backup", "institutions_tools", "real_estate_tools"],
)
def test_modules_share_portal_url_validator(module: object) -> None:
    assert module._validate_portal_url is connector_config.validate_portal_url  # type: ignore[attr-defined]


def test_backup_reexports_shared_gdrive_oauth_slug() -> None:
    assert backup.SHARED_GDRIVE_OAUTH_SLUG is connector_config.SHARED_GDRIVE_OAUTH_SLUG


def test_credential_free_connector_types_are_subset_of_allowed() -> None:
    assert connector_config.CREDENTIAL_FREE_CONNECTOR_TYPES <= connector_config.ALLOWED_CONNECTOR_TYPES


def test_slug_and_country_group_regexes_reject_trailing_newline() -> None:
    assert connector_config.SLUG_RE.match("my_slug") is not None
    assert connector_config.SLUG_RE.match("my_slug\n") is None
    assert connector_config.PORTAL_COUNTRY_GROUP_RE.match("US") is not None
    assert connector_config.PORTAL_COUNTRY_GROUP_RE.match("US\n") is None


def test_every_connector_type_has_a_config_key_allowlist() -> None:
    assert set(connector_config.ALLOWED_CONFIG_KEYS_BY_CONNECTOR) == set(connector_config.ALLOWED_CONNECTOR_TYPES)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, None),
        ("   ", None),
        (" https://portal.example.invalid/owner ", "https://portal.example.invalid/owner"),
        ("http://portal.example.invalid", "http://portal.example.invalid"),
    ],
)
def test_validate_portal_url_accepts(raw: str | None, expected: str | None) -> None:
    assert connector_config.validate_portal_url(raw) == expected


@pytest.mark.parametrize(
    "raw",
    [
        123,
        "ftp://portal.example.invalid",
        "https://",
        "https://user:pw@portal.example.invalid",
        "https://user@portal.example.invalid",
        "https://:pw@portal.example.invalid",
        "https://portal.example.invalid/a b",
        "https://portal.example.invalid/\x7f",
        "https://portal.example.invalid/" + "a" * 2048,
    ],
)
def test_validate_portal_url_rejects(raw: object) -> None:
    with pytest.raises(ValueError, match="portal_url"):
        connector_config.validate_portal_url(raw)
