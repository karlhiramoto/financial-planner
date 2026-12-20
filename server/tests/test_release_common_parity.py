"""Parity tests keeping standalone `scripts/install_plugin.py` in lockstep with `_release_common.py`."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from typing import Any

import pytest

from financial_planner import _release_common

REPO_ROOT = Path(__file__).resolve().parents[2]


def _load_installer() -> Any:
    path = REPO_ROOT / "scripts" / "install_plugin.py"
    spec = importlib.util.spec_from_file_location("fp_install_plugin_parity", path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["fp_install_plugin_parity"] = mod
    spec.loader.exec_module(mod)
    return mod


def test_install_plugin_constants_match_release_common() -> None:
    installer = _load_installer()
    assert installer.GITHUB_REPO_OWNER == _release_common.GITHUB_REPO_OWNER
    assert installer.GITHUB_REPO_NAME == _release_common.GITHUB_REPO_NAME
    assert installer.ALLOWED_DOWNLOAD_HOSTS == _release_common.ALLOWED_DOWNLOAD_HOSTS
    assert installer.WINDOWS_RESERVED_NAMES == _release_common.WINDOWS_RESERVED_NAMES
    assert installer.MAX_ZIP_FILES == _release_common.MAX_ZIP_FILES
    assert installer.MAX_ZIP_SINGLE_FILE_BYTES == _release_common.MAX_ZIP_SINGLE_FILE_BYTES
    assert installer.MAX_ZIP_TOTAL_BYTES == _release_common.MAX_ZIP_TOTAL_BYTES
    assert installer.INSTALL_SOURCE_RELEASE_INSTALLER == _release_common.INSTALL_SOURCE_RELEASE_INSTALLER
    assert installer.UI_BUNDLE_REL == _release_common.UI_BUNDLE_REL


@pytest.mark.parametrize(
    "raw",
    ["1.0.0", "v1.2.3", "1.2", "1.2.3-rc1", "", "abc", "vv1.0.0"],
)
def test_install_plugin_parse_semver_parity(raw: str) -> None:
    installer = _load_installer()
    assert installer.parse_semver(raw) == _release_common.parse_semver(raw)


def test_install_plugin_parse_sha256sums_parity() -> None:
    installer = _load_installer()
    a = "a" * 64
    b = "b" * 64
    sample = f"# comment\n{a}  dashboard-v1.0.0.html\n{b} *./plugin.zip\n{a}  ../evil.zip\n"
    assert installer.parse_sha256sums(sample) == _release_common.parse_sha256sums(sample)

    conflict = f"{a}  dup.zip\n{b}  dup.zip\n"
    with pytest.raises(installer.InstallError):
        installer.parse_sha256sums(conflict)
    with pytest.raises(_release_common.ReleaseError):
        _release_common.parse_sha256sums(conflict)


@pytest.mark.parametrize(
    ("member", "ok"),
    [
        ("plugin.json", True),
        ("server/src/financial_planner/main.py", True),
        ("../escape.py", False),
        ("/etc/passwd", False),
        ("C:/Windows/win.ini", False),
        ("server/CON.py", False),
        ("bad\x00name.py", False),
        ("trailing_dot./file.py", False),
    ],
)
def test_install_plugin_safe_zip_member_path_parity(member: str, ok: bool) -> None:
    installer = _load_installer()
    if ok:
        assert installer._safe_zip_member_path(member) == _release_common.safe_zip_member_path(member)
    else:
        with pytest.raises(installer.InstallError):
            installer._safe_zip_member_path(member)
        with pytest.raises(_release_common.ReleaseError):
            _release_common.safe_zip_member_path(member)


def test_install_plugin_collision_check_detects_wildcard_registration(tmp_path: Path) -> None:
    installer = _load_installer()
    checkout_parent = tmp_path / "work"
    checkout_plugin = checkout_parent / "financial-planner"
    checkout_plugin.mkdir(parents=True)
    (checkout_plugin / "plugin.json").write_text(json.dumps({"name": "financial-planner"}), encoding="utf-8")

    target_dir = tmp_path / "installed" / "financial-planner"
    target_dir.mkdir(parents=True)

    plugins_json = tmp_path / "plugins.json"
    plugins_json.write_text(
        json.dumps({"entries": [{"path": str(checkout_parent), "include_only": None}]}),
        encoding="utf-8",
    )
    warning = installer._check_plugins_json_collision(target_dir, plugins_json_path=plugins_json)
    assert warning is not None
    assert "Existing checkout registration" in warning
