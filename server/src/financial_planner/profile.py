"""Private user profile configuration (`${PLUGIN_DATA}/profile.yaml`).

This schema stores zero credentials (all tokens live in OS Keyring) and is
persisted exclusively inside `${PLUGIN_DATA}`, never inside the git repository.
"""

from __future__ import annotations

import os
import re
import sys
import threading
import time
from collections.abc import Mapping
from datetime import date, datetime
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator

GDRIVE_FOLDER_URL_RE = re.compile(r"/folders/([a-zA-Z0-9_-]{10,})")
GDRIVE_RAW_ID_RE = re.compile(r"^[a-zA-Z0-9_-]{10,}$")
ISO_BIRTH_DATE_RE = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")


def ensure_private_dir(path: Path) -> Path:
    """Create directory if absent and enforce 0700 permissions on POSIX hosts."""
    path = Path(path)
    path.mkdir(parents=True, exist_ok=True)
    if sys.platform != "win32":
        try:
            os.chmod(path, 0o700)
        except OSError:
            pass
    return path


def parse_gdrive_folder_id(url_or_id: str) -> str:
    """Extract a Google Drive folder ID from a Drive folder URL or raw ID."""
    cleaned = url_or_id.strip()
    match = GDRIVE_FOLDER_URL_RE.search(cleaned)
    if match:
        return match.group(1)
    if GDRIVE_RAW_ID_RE.match(cleaned):
        return cleaned
    raise ValueError(
        "Invalid Google Drive folder URL or ID. Expected a drive.google.com/drive/folders/<ID> URL or raw folder ID."
    )


class CountryGroupConfig(BaseModel):
    label: str
    expected_ip_countries: list[str] = Field(default_factory=list)


class AllocationTargetConfig(BaseModel):
    category: str
    target_pct: float = Field(ge=0.0, le=100.0)
    drift_band_abs_pct: float = Field(default=2.0, ge=0.0, le=50.0)
    drift_band_rel_pct: float = Field(default=20.0, ge=0.0, le=200.0)
    preferred_ticker: str | None = None


class GDriveFolderConfig(BaseModel):
    folder_id: str
    label: str
    recursive: bool = True
    parser_hint: Literal[
        "auto",
        "appfolio_pdf",
        "propertyware_pdf",
        "broker_csv_ofx",
        "bank_csv_ofx",
        "mortgage_pdf",
        "hoa_statement",
        "tax_doc_pdf",
    ] = "auto"
    institution_id: str | None = None
    property_id: str | None = None
    enabled: bool = True
    last_synced_at: str | None = None

    @field_validator("folder_id")
    @classmethod
    def _validate_folder_id(cls, value: str) -> str:
        return parse_gdrive_folder_id(value)


class PlanningAssumptions(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)

    birth_date: str | None = Field(default=None)
    current_age: int = Field(default=42, ge=18, le=100)
    retirement_age: int = Field(default=55, ge=25, le=100)
    life_expectancy: int = Field(default=92, ge=50, le=120)
    annual_spend_usd: float = Field(default=45000.0, ge=0.0, le=1e9)
    annual_spend_eur: float = Field(default=42000.0, ge=0.0, le=1e9)
    expected_equity_return_real: float = Field(default=0.055, ge=-0.05, le=0.20)
    expected_bond_return_real: float = Field(default=0.018, ge=-0.05, le=0.15)
    equity_volatility: float = Field(default=0.16, ge=0.01, le=0.60)
    bond_volatility: float = Field(default=0.06, ge=0.005, le=0.30)
    inflation_rate: float = Field(default=0.025, ge=0.0, le=0.15)
    withdrawal_strategy: Literal["fixed_real", "guardrails", "vpw"] = "guardrails"
    social_security_age: int = Field(default=67, ge=62, le=75)
    social_security_annual_usd: float = Field(default=28000.0, ge=0.0, le=1e9)
    eu_pension_age: int = Field(default=65, ge=55, le=75)
    eu_pension_annual_eur: float = Field(default=14000.0, ge=0.0, le=1e9)

    @field_validator("birth_date", mode="before")
    @classmethod
    def _validate_birth_date(cls, value: Any) -> str | None:
        if value is None:
            return None
        if isinstance(value, date) and not isinstance(value, datetime):
            cleaned = value.isoformat()
        elif isinstance(value, str):
            if _CONTROL_CHAR_RE.search(value):
                raise ValueError("birth_date cannot contain control characters.")
            cleaned = value.strip()
            if not cleaned:
                return None
        else:
            raise ValueError("birth_date must be an ISO YYYY-MM-DD string or null.")
        if not ISO_BIRTH_DATE_RE.match(cleaned):
            raise ValueError("birth_date must be formatted as YYYY-MM-DD.")
        try:
            dob = date.fromisoformat(cleaned)
        except ValueError as exc:
            raise ValueError(f"Invalid birth_date '{cleaned}': {exc}") from exc
        today = date.today()
        if dob > today:
            raise ValueError("birth_date cannot be in the future.")
        age_years = today.year - dob.year - ((today.month, today.day) < (dob.month, dob.day))
        if age_years < 18 or age_years > 119:
            raise ValueError(f"birth_date '{cleaned}' implies age {age_years}, which must be between 18 and 119.")
        return dob.isoformat()

    def effective_current_age(self, as_of: date | None = None) -> int:
        """Return effective current age, dynamically computed from `birth_date` when configured."""
        if self.birth_date:
            dob = date.fromisoformat(self.birth_date)
            today = as_of or date.today()
            years = today.year - dob.year - ((today.month, today.day) < (dob.month, dob.day))
            return max(18, min(100, years))
        return int(self.current_age)


LEGACY_EU_EXPECTED_IP_COUNTRIES: tuple[str, ...] = ("ES", "DE", "FR", "NL", "IE", "PT", "IT")


def resolve_expected_ip_countries(
    country_groups: Mapping[str, CountryGroupConfig],
    country_group: str,
) -> list[str]:
    """Resolve allowed outbound IP ISO codes for a country_group, preserving legacy EU fallback."""
    cg = country_group.strip().upper()
    if not cg or cg == "GLOBAL":
        return []
    group_cfg = country_groups.get(cg)
    if group_cfg is not None:
        return [c.upper() for c in group_cfg.expected_ip_countries]
    if cg == "EU":
        return list(LEGACY_EU_EXPECTED_IP_COUNTRIES)
    return [cg]


def _default_country_groups() -> dict[str, CountryGroupConfig]:
    return {
        "US": CountryGroupConfig(label="United States", expected_ip_countries=["US"]),
        "ES": CountryGroupConfig(label="Spain / EU", expected_ip_countries=["ES"]),
        "GLOBAL": CountryGroupConfig(label="Global (No VPN Required)", expected_ip_countries=[]),
    }


def _default_allocation_targets() -> list[AllocationTargetConfig]:
    return [
        AllocationTargetConfig(category="S&P 500", target_pct=25.0, drift_band_abs_pct=2.0, preferred_ticker="VOO"),
        AllocationTargetConfig(category="US Equity", target_pct=10.0, drift_band_abs_pct=2.0, preferred_ticker="VTI"),
        AllocationTargetConfig(category="Growth", target_pct=10.0, drift_band_abs_pct=2.0, preferred_ticker="SCHG"),
        AllocationTargetConfig(category="Value", target_pct=5.0, drift_band_abs_pct=2.0, preferred_ticker="VBR"),
        AllocationTargetConfig(category="Small Cap", target_pct=5.0, drift_band_abs_pct=2.0, preferred_ticker="VTWO"),
        AllocationTargetConfig(category="Tech", target_pct=5.0, drift_band_abs_pct=2.0, preferred_ticker="QQQ"),
        AllocationTargetConfig(category="International Equity", target_pct=15.0, drift_band_abs_pct=2.0, preferred_ticker="VEA"),
        AllocationTargetConfig(category="European Equity", target_pct=10.0, drift_band_abs_pct=2.0, preferred_ticker="VGK"),
        AllocationTargetConfig(category="US Fixed Income", target_pct=10.0, drift_band_abs_pct=2.0, preferred_ticker="BND"),
        AllocationTargetConfig(category="REIT", target_pct=5.0, drift_band_abs_pct=1.5, preferred_ticker="VNQ"),
    ]


def _default_swap_pairs() -> dict[str, list[str]]:
    return {
        "VOO": ["RSP", "XLG"],
        "SPY": ["RSP", "XLG"],
        "VTI": ["ITOT", "SCHB"],
        "ITOT": ["VTI", "SCHB"],
        "SCHB": ["VTI", "ITOT"],
        "QQQ": ["VGT", "XLK", "FTEC"],
        "VUG": ["SCHG", "IWF", "VOOG"],
        "SCHG": ["VUG", "IWF", "VOOG"],
        "VBR": ["AVUV", "IWN", "SLYV"],
        "VTWO": ["VB", "IJR", "SCHA"],
        "XLE": ["VDE", "FENY"],
        "VEA": ["IXUS", "IEFA"],
        "VGK": ["IEUR", "EZU"],
        "VNQ": ["SCHH", "IYR"],
        "BND": ["AGG", "SCHZ"],
    }


class UserProfile(BaseModel):
    model_config = ConfigDict(validate_assignment=True)

    base_currency: Literal["USD", "EUR"] = "USD"
    secondary_currency: Literal["USD", "EUR"] = "EUR"
    tax_residency_pack: Literal["US", "ES", "US_ES", "EU_GENERIC"] = "US_ES"
    ip_preflight_enabled: bool = True
    auto_check_updates: bool = False
    default_sync_cadence_hours: int = Field(default=24, ge=1, le=720)
    country_groups: dict[str, CountryGroupConfig] = Field(default_factory=_default_country_groups)
    allocation_targets: list[AllocationTargetConfig] = Field(default_factory=_default_allocation_targets)
    swap_pairs: dict[str, list[str]] = Field(default_factory=_default_swap_pairs)
    gdrive_folders: list[GDriveFolderConfig] = Field(default_factory=list)
    planning_assumptions: PlanningAssumptions = Field(default_factory=PlanningAssumptions)


def decode_profile_bytes(raw_bytes: bytes) -> str:
    """Decode profile.yaml bytes strictly, supporting UTF-8 (with/without BOM) and UTF-16 BOMs."""
    if raw_bytes.startswith(b"\xff\xfe"):
        return raw_bytes[2:].decode("utf-16-le")
    if raw_bytes.startswith(b"\xfe\xff"):
        return raw_bytes[2:].decode("utf-16-be")
    if raw_bytes.startswith(b"\xef\xbb\xbf"):
        return raw_bytes[3:].decode("utf-8")
    return raw_bytes.decode("utf-8")


def parse_profile_bytes(raw_bytes: bytes, *, allow_empty: bool = False) -> UserProfile:
    """Parse and validate `profile.yaml` bytes strictly without mutating disk."""
    text = decode_profile_bytes(raw_bytes)
    if not text.strip():
        if allow_empty:
            return UserProfile()
        raise ValueError("profile.yaml is empty")
    raw = yaml.safe_load(text)
    if raw is None:
        if allow_empty:
            raw = {}
        else:
            raise ValueError("profile.yaml contains no YAML document")
    if not isinstance(raw, dict):
        raise ValueError("profile.yaml root must be a YAML mapping")
    return UserProfile.model_validate(raw)


def load_profile(data_dir: Path) -> UserProfile:
    """Load private profile.yaml from `${PLUGIN_DATA}` or create default profile."""
    data_dir = ensure_private_dir(data_dir)
    path = data_dir / "profile.yaml"
    if not path.exists():
        profile = UserProfile()
        save_profile(data_dir, profile)
        return profile
    return parse_profile_bytes(path.read_bytes(), allow_empty=True)


def save_profile_with_bytes(data_dir: Path, profile: UserProfile) -> tuple[Path, bytes]:
    """Persist private profile.yaml atomically inside `${PLUGIN_DATA}` and return (path, written_bytes)."""
    data_dir = ensure_private_dir(data_dir)
    path = data_dir / "profile.yaml"
    tmp_path = data_dir / f"profile.yaml.{os.getpid()}.{threading.get_ident()}.tmp"
    dumped_bytes = yaml.safe_dump(profile.model_dump(mode="json"), sort_keys=False).encode("utf-8")
    tmp_path.write_bytes(dumped_bytes)
    try:
        for attempt in range(4):
            try:
                tmp_path.replace(path)
                break
            except PermissionError:
                if attempt == 3:
                    raise
                time.sleep(0.02 * (attempt + 1))
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
    return path, dumped_bytes


def save_profile(data_dir: Path, profile: UserProfile) -> Path:
    """Persist private profile.yaml atomically inside `${PLUGIN_DATA}`."""
    path, _ = save_profile_with_bytes(data_dir, profile)
    return path
