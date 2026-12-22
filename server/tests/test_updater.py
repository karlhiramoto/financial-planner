"""Comprehensive tests for deterministic plugin update checking, verification, and installation."""

from __future__ import annotations

import asyncio
import hashlib
import json
import stat
import subprocess
import zipfile
from datetime import datetime, timedelta, UTC
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx

from financial_planner import updater
from financial_planner.main import create_server
from financial_planner.secrets import MemorySecretStore


def _make_valid_release_zip(
    zip_path: Path,
    *,
    version: str = "0.2.0",
    extra_files: dict[str, bytes] | None = None,
    html_content: bytes = b"<!doctype html><html><body><h1>Dashboard v0.2.0</h1></body></html>",
    include_metadata: bool = True,
) -> tuple[bytes, str]:
    files: dict[str, bytes] = {
        "plugin.json": json.dumps({"name": "financial-planner", "version": version}).encode("utf-8"),
        "mcp_config.json": json.dumps({"mcpServers": {"planner": {"command": "uv"}}}).encode("utf-8"),
        "hooks.json": json.dumps({"financial-readonly-guard": {"PreToolUse": []}}).encode("utf-8"),
        "hooks/readonly_guard.py": b"print('{}')\n",
        "server/src/financial_planner/ui_dist/dashboard.html": html_content,
        "server/src/financial_planner/sample.py": f'VERSION = "{version}"\n'.encode("utf-8"),
    }
    if extra_files:
        files.update(extra_files)
    managed = sorted(list(files.keys()) + (["RELEASE_METADATA.json"] if include_metadata else []))
    if include_metadata:
        files["RELEASE_METADATA.json"] = json.dumps(
            {
                "schema_version": 1,
                "version": version,
                "tag": f"v{version}",
                "managed_files": managed,
            }
        ).encode("utf-8")

    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for arcname, raw in sorted(files.items()):
            zf.writestr(arcname, raw)

    raw_zip = zip_path.read_bytes()
    return raw_zip, hashlib.sha256(raw_zip).hexdigest()


def _seed_managed_plugin_root(root: Path, *, version: str = "0.1.0", extra_managed: dict[str, bytes] | None = None) -> None:
    root.mkdir(parents=True, exist_ok=True)
    files: dict[str, bytes] = {
        "plugin.json": json.dumps({"name": "financial-planner", "version": version}).encode("utf-8"),
        "mcp_config.json": json.dumps({"mcpServers": {"planner": {"command": "uv"}}}).encode("utf-8"),
        "hooks.json": json.dumps({"financial-readonly-guard": {"PreToolUse": []}}).encode("utf-8"),
        "hooks/readonly_guard.py": b"print('{}')\n",
        "server/src/financial_planner/ui_dist/dashboard.html": b"<!doctype html><html><body>Old UI</body></html>",
        "server/src/financial_planner/sample.py": f'VERSION = "{version}"\n'.encode("utf-8"),
    }
    if extra_managed:
        files.update(extra_managed)
    managed = sorted(list(files.keys()) + ["RELEASE_METADATA.json"])
    files["RELEASE_METADATA.json"] = json.dumps(
        {
            "schema_version": 1,
            "install_source": updater.INSTALL_SOURCE_RELEASE_INSTALLER,
            "version": version,
            "tag": f"v{version}",
            "managed_files": managed,
        }
    ).encode("utf-8")
    for rel, raw in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(raw)


def test_parse_semver_and_is_newer_version() -> None:
    assert updater.parse_semver("0.1.0") == (0, 1, 0)
    assert updater.parse_semver("v1.2.3") == (1, 2, 3)
    assert updater.parse_semver("v1.2.3-beta.1") is None
    assert updater.parse_semver("not-a-version") is None
    assert updater.is_newer_version("0.2.0", "0.1.0") is True
    assert updater.is_newer_version("v0.1.1", "0.1.0") is True
    assert updater.is_newer_version("0.1.0", "0.1.0") is False
    assert updater.is_newer_version("0.0.9", "0.1.0") is False
    assert updater.is_newer_version("0.2.0-rc1", "0.1.0") is False


def test_detect_install_mode(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Git checkout
    git_dir = tmp_path / "git_repo"
    git_dir.mkdir()
    (git_dir / "plugin.json").write_text('{"version":"0.1.0"}', encoding="utf-8")
    (git_dir / ".git").mkdir()
    assert updater.detect_install_mode(git_dir) == "git_checkout"

    # Managed release (explicitly stamped by install_plugin.py)
    rel_dir = tmp_path / "rel_plugin"
    _seed_managed_plugin_root(rel_dir)
    assert updater.detect_install_mode(rel_dir) == "release_managed"

    # Raw unpacked release archive (e.g. Marketplace mirror with install_source="release_archive") stays marketplace_readonly
    raw_archive_dir = tmp_path / "raw_archive_plugin"
    _seed_managed_plugin_root(raw_archive_dir)
    raw_meta = json.loads((raw_archive_dir / "RELEASE_METADATA.json").read_text(encoding="utf-8"))
    raw_meta["install_source"] = "release_archive"
    (raw_archive_dir / "RELEASE_METADATA.json").write_text(json.dumps(raw_meta), encoding="utf-8")
    assert updater.detect_install_mode(raw_archive_dir) == "marketplace_readonly"

    # Writable directory under .gemini/config/plugins WITHOUT RELEASE_METADATA.json is Marketplace-managed, NOT release_managed
    mkt_dir = tmp_path / ".gemini" / "config" / "plugins" / "financial-planner"
    mkt_dir.mkdir(parents=True)
    (mkt_dir / "plugin.json").write_text('{"version":"0.1.0"}', encoding="utf-8")
    assert updater.detect_install_mode(mkt_dir) == "marketplace_readonly"

    # Read-only / Marketplace
    ro_dir = tmp_path / "ro_plugin"
    ro_dir.mkdir()
    (ro_dir / "plugin.json").write_text('{"version":"0.1.0"}', encoding="utf-8")
    monkeypatch.setattr(updater, "_is_dir_writable", lambda _p: False)
    assert updater.detect_install_mode(ro_dir) == "marketplace_readonly"

    # Unknown (missing plugin.json)
    empty = tmp_path / "empty"
    empty.mkdir()
    assert updater.detect_install_mode(empty) == "unknown"


def test_validate_github_url_ssrf_and_scheme_pinning() -> None:
    good_api = updater.validate_github_url(
        updater.GITHUB_LATEST_RELEASE_URL,
        allowed_hosts=updater.ALLOWED_API_HOSTS,
        expect_api=True,
    )
    assert good_api == updater.GITHUB_LATEST_RELEASE_URL

    with pytest.raises(updater.PluginUpdateError, match="non-HTTPS"):
        updater.validate_github_url("http://api.github.com/repos/karlhiramoto/financial-planner/releases/latest", allowed_hosts=updater.ALLOWED_API_HOSTS, expect_api=True)
    with pytest.raises(updater.PluginUpdateError, match="untrusted"):
        updater.validate_github_url("https://evil.example.com/releases/latest", allowed_hosts=updater.ALLOWED_API_HOSTS, expect_api=True)
    with pytest.raises(updater.PluginUpdateError, match="outside"):
        updater.validate_github_url("https://api.github.com/repos/other/repo/releases/latest", allowed_hosts=updater.ALLOWED_API_HOSTS, expect_api=True)
    with pytest.raises(updater.PluginUpdateError, match="outside"):
        updater.validate_github_url("https://github.com/other/repo/releases/download/v1.0.0/x.zip", allowed_hosts=updater.ALLOWED_DOWNLOAD_HOSTS)
    with pytest.raises(updater.PluginUpdateError, match="credentials"):
        updater.validate_github_url("https://user:pass@github.com/karlhiramoto/financial-planner/releases/download/v1.0.0/x.zip", allowed_hosts=updater.ALLOWED_DOWNLOAD_HOSTS)
    with pytest.raises(updater.PluginUpdateError, match="credentials"):
        updater.validate_github_url("https://@github.com/karlhiramoto/financial-planner/releases/download/v1.0.0/x.zip", allowed_hosts=updater.ALLOWED_DOWNLOAD_HOSTS)
    with pytest.raises(updater.PluginUpdateError, match="port"):
        updater.validate_github_url("https://api.github.com:8443/repos/karlhiramoto/financial-planner/releases/latest", allowed_hosts=updater.ALLOWED_API_HOSTS, expect_api=True)
    with pytest.raises(updater.PluginUpdateError, match="traversal"):
        updater.validate_github_url("https://github.com/karlhiramoto/financial-planner/releases/download/../../../attacker/repo/releases/download/v1.0.0/x.zip", allowed_hosts=updater.ALLOWED_DOWNLOAD_HOSTS)
    with pytest.raises(updater.PluginUpdateError, match="traversal"):
        updater.validate_github_url("https://github.com/karlhiramoto/financial-planner/releases/download/%2e%2e/evil.zip", allowed_hosts=updater.ALLOWED_DOWNLOAD_HOSTS)
    with pytest.raises(updater.PluginUpdateError, match="outside"):
        updater.validate_github_url("https://api.github.com/repos/karlhiramoto/financial-planner/releases-evil", allowed_hosts=updater.ALLOWED_API_HOSTS, expect_api=True)
    with pytest.raises(updater.PluginUpdateError, match="malformed"):
        updater.validate_github_url("https://github.com\\evil.com/karlhiramoto/financial-planner/releases/download/v1.0.0/x.zip", allowed_hosts=updater.ALLOWED_DOWNLOAD_HOSTS)


def test_cached_status_zero_network_and_should_auto_check(tmp_path: Path) -> None:
    plugin_root = tmp_path / "plugin"
    data_dir = tmp_path / "data"
    _seed_managed_plugin_root(plugin_root, version="0.1.0")

    # Default opt-out: should_auto_check must be False
    s_off = updater.get_cached_update_status(data_dir, plugin_root=plugin_root, auto_check_updates=False)
    assert s_off["current_version"] == "0.1.0"
    assert s_off["install_mode"] == "release_managed"
    assert s_off["should_auto_check"] is False
    assert s_off["update_available"] is False

    # Opt-in with no cache: should_auto_check is True
    s_on = updater.get_cached_update_status(data_dir, plugin_root=plugin_root, auto_check_updates=True)
    assert s_on["should_auto_check"] is True

    # Fresh cache (< 24h): should_auto_check becomes False
    now_iso = datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    updater._save_update_state(data_dir, {"last_checked_at": now_iso, "latest_version": "0.2.0"})
    s_fresh = updater.get_cached_update_status(data_dir, plugin_root=plugin_root, auto_check_updates=True)
    assert s_fresh["should_auto_check"] is False
    assert s_fresh["update_available"] is True
    assert s_fresh["latest_version"] == "0.2.0"

    # Stale cache (> 24h): should_auto_check flips back to True
    stale_iso = (datetime.now(UTC) - timedelta(hours=25)).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    updater._save_update_state(data_dir, {"last_checked_at": stale_iso, "latest_version": "0.2.0"})
    s_stale = updater.get_cached_update_status(data_dir, plugin_root=plugin_root, auto_check_updates=True)
    assert s_stale["should_auto_check"] is True


@respx.mock
def test_check_for_updates_ttl_and_etag_304(tmp_path: Path) -> None:
    plugin_root = tmp_path / "plugin"
    data_dir = tmp_path / "data"
    _seed_managed_plugin_root(plugin_root, version="0.1.0")

    route = respx.get(updater.GITHUB_LATEST_RELEASE_URL).mock(
        return_value=httpx.Response(
            200,
            headers={"ETag": '"etag-v020"'},
            json={
                "tag_name": "v0.2.0",
                "html_url": f"https://github.com/{updater.GITHUB_REPO_OWNER}/{updater.GITHUB_REPO_NAME}/releases/tag/v0.2.0",
                "body": "Bug fixes and faster charts.",
                "published_at": "2026-12-19T12:00:00Z",
                "assets": [
                    {
                        "name": "financial-planner-v0.2.0-plugin.zip",
                        "browser_download_url": f"https://github.com/{updater.GITHUB_REPO_OWNER}/{updater.GITHUB_REPO_NAME}/releases/download/v0.2.0/financial-planner-v0.2.0-plugin.zip",
                    },
                    {
                        "name": "SHA256SUMS.txt",
                        "browser_download_url": f"https://github.com/{updater.GITHUB_REPO_OWNER}/{updater.GITHUB_REPO_NAME}/releases/download/v0.2.0/SHA256SUMS.txt",
                    },
                ],
            },
        )
    )

    with httpx.Client(follow_redirects=False) as client:
        res1 = updater.check_for_updates(data_dir, plugin_root=plugin_root, force=False, http_client=client)
        assert res1["update_available"] is True
        assert res1["latest_version"] == "0.2.0"
        assert res1["cached"] is False
        assert route.call_count == 1

        # Second non-forced check within 24h returns cache with zero network calls.
        res2 = updater.check_for_updates(data_dir, plugin_root=plugin_root, force=False, http_client=client)
        assert res2["cached"] is True
        assert route.call_count == 1

        # Expire timestamp and return 304 Not Modified on ETag match.
        stale_iso = (datetime.now(UTC) - timedelta(hours=26)).replace(microsecond=0).isoformat().replace("+00:00", "Z")
        state = updater._load_update_state(data_dir)
        state["last_checked_at"] = stale_iso
        updater._save_update_state(data_dir, state)

        route.mock(return_value=httpx.Response(304))
        res3 = updater.check_for_updates(data_dir, plugin_root=plugin_root, force=False, http_client=client)
        assert res3["latest_version"] == "0.2.0"
        assert res3["cached"] is True
        assert route.calls[-1].request.headers.get("If-None-Match") == '"etag-v020"'


@respx.mock
def test_apply_plugin_update_release_managed_verifies_sha_prunes_obsolete_and_preserves_data(tmp_path: Path) -> None:
    plugin_root = tmp_path / "plugin"
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    (data_dir / "ledger.db").write_bytes(b"SQLITE_USER_DATA")
    _seed_managed_plugin_root(
        plugin_root,
        version="0.1.0",
        extra_managed={"server/src/financial_planner/obsolete.py": b"OLD = 1\n"},
    )
    (plugin_root / "user_untracked_note.txt").write_text("keep me", encoding="utf-8")

    zip_bytes, zip_sha = _make_valid_release_zip(tmp_path / "built.zip", version="0.2.0")
    dl_base = f"https://github.com/{updater.GITHUB_REPO_OWNER}/{updater.GITHUB_REPO_NAME}/releases/download/v0.2.0"
    cdn_zip = "https://objects.githubusercontent.com/github-production-release-asset/v020.zip"

    respx.get(updater.GITHUB_LATEST_RELEASE_URL).mock(
        return_value=httpx.Response(
            200,
            json={
                "tag_name": "v0.2.0",
                "html_url": f"https://github.com/{updater.GITHUB_REPO_OWNER}/{updater.GITHUB_REPO_NAME}/releases/tag/v0.2.0",
                "assets": [
                    {"name": "financial-planner-v0.2.0-plugin.zip", "browser_download_url": f"{dl_base}/financial-planner-v0.2.0-plugin.zip"},
                    {"name": "SHA256SUMS.txt", "browser_download_url": f"{dl_base}/SHA256SUMS.txt"},
                ],
            },
        )
    )
    respx.get(f"{dl_base}/SHA256SUMS.txt").mock(
        return_value=httpx.Response(200, text=f"{zip_sha}  financial-planner-v0.2.0-plugin.zip\n")
    )
    # Exercise verified HTTPS redirect to GitHub's CDN host
    respx.get(f"{dl_base}/financial-planner-v0.2.0-plugin.zip").mock(
        return_value=httpx.Response(302, headers={"Location": cdn_zip})
    )
    respx.get(cdn_zip).mock(return_value=httpx.Response(200, content=zip_bytes))

    with httpx.Client(follow_redirects=False) as client:
        res = updater.apply_plugin_update(data_dir, plugin_root=plugin_root, http_client=client)

    assert res["status"] == "updated"
    assert res["previous_version"] == "0.1.0"
    assert res["new_version"] == "0.2.0"
    assert res["restart_required"] is True
    assert updater.read_installed_version(plugin_root) == "0.2.0"
    assert not (plugin_root / "server/src/financial_planner/obsolete.py").exists()
    assert (plugin_root / "user_untracked_note.txt").read_text(encoding="utf-8") == "keep me"
    assert (data_dir / "ledger.db").read_bytes() == b"SQLITE_USER_DATA"


@respx.mock
def test_apply_plugin_update_rejects_sha_mismatch_and_untrusted_redirect(tmp_path: Path) -> None:
    plugin_root = tmp_path / "plugin"
    data_dir = tmp_path / "data"
    _seed_managed_plugin_root(plugin_root, version="0.1.0")
    zip_bytes, _ = _make_valid_release_zip(tmp_path / "built.zip", version="0.2.0")
    dl_base = f"https://github.com/{updater.GITHUB_REPO_OWNER}/{updater.GITHUB_REPO_NAME}/releases/download/v0.2.0"

    respx.get(updater.GITHUB_LATEST_RELEASE_URL).mock(
        return_value=httpx.Response(
            200,
            json={
                "tag_name": "v0.2.0",
                "assets": [
                    {"name": "financial-planner-v0.2.0-plugin.zip", "browser_download_url": f"{dl_base}/financial-planner-v0.2.0-plugin.zip"},
                    {"name": "SHA256SUMS.txt", "browser_download_url": f"{dl_base}/SHA256SUMS.txt"},
                ],
            },
        )
    )
    respx.get(f"{dl_base}/SHA256SUMS.txt").mock(
        return_value=httpx.Response(200, text=f"{'0' * 64}  financial-planner-v0.2.0-plugin.zip\n")
    )
    respx.get(f"{dl_base}/financial-planner-v0.2.0-plugin.zip").mock(
        return_value=httpx.Response(200, content=zip_bytes)
    )

    with httpx.Client(follow_redirects=False) as client, pytest.raises(updater.PluginUpdateError, match="SHA-256"):
        updater.apply_plugin_update(data_dir, plugin_root=plugin_root, http_client=client)
    assert updater.read_installed_version(plugin_root) == "0.1.0"

    # Untrusted redirect target must be rejected
    respx.get(f"{dl_base}/SHA256SUMS.txt").mock(
        return_value=httpx.Response(302, headers={"Location": "https://evil.example.com/SHA256SUMS.txt"})
    )
    with httpx.Client(follow_redirects=False) as client, pytest.raises(updater.PluginUpdateError, match="untrusted"):
        updater.apply_plugin_update(data_dir, plugin_root=plugin_root, http_client=client)


def test_extract_and_verify_rejects_hostile_archives(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. Zip-slip traversal
    slip_zip = tmp_path / "slip.zip"
    with zipfile.ZipFile(slip_zip, "w") as zf:
        zf.writestr("../escape.py", b"bad")
    with pytest.raises(updater.PluginUpdateError, match="Path traversal"):
        updater.extract_and_verify_plugin_zip(slip_zip, tmp_path / "s1", expected_version="0.2.0")

    # 2. Symlink entry
    sym_zip = tmp_path / "sym.zip"
    with zipfile.ZipFile(sym_zip, "w") as zf:
        info = zipfile.ZipInfo("link.py")
        info.external_attr = (stat.S_IFLNK | 0o777) << 16
        zf.writestr(info, b"/etc/passwd")
    with pytest.raises(updater.PluginUpdateError, match="Symlink"):
        updater.extract_and_verify_plugin_zip(sym_zip, tmp_path / "s2", expected_version="0.2.0")

    # 3. CSP violation in dashboard.html (including first-attribute-wins duplicate attr & <iframe src> & <meta refresh>)
    for bad_html in (
        b'<!doctype html><html><head><script src="https://evil.cdn/x.js"></script></head></html>',
        b'<!doctype html><html><head><script src="https://evil.cdn/x.js" src=""></script></head></html>',
        b'<!doctype html><html><head><link href="https://evil.cdn/a.css" href="data:text/css,"></head></html>',
        b'<!doctype html><html><body><iframe src="https://evil.cdn/frame"></iframe></body></html>',
        b'<!doctype html><html><head><meta http-equiv="refresh" content="0; url=https://evil.cdn"></head></html>',
    ):
        csp_zip = tmp_path / f"csp_{hashlib.sha256(bad_html).hexdigest()[:8]}.zip"
        _make_valid_release_zip(csp_zip, version="0.2.0", html_content=bad_html)
        with pytest.raises(updater.PluginUpdateError, match="CSP"):
            updater.extract_and_verify_plugin_zip(csp_zip, tmp_path / f"s3_{csp_zip.stem}", expected_version="0.2.0")

    # 4. Version mismatch inside zip
    ver_zip = tmp_path / "ver.zip"
    _make_valid_release_zip(ver_zip, version="0.1.9")
    with pytest.raises(updater.PluginUpdateError, match="does not match expected version"):
        updater.extract_and_verify_plugin_zip(ver_zip, tmp_path / "s4", expected_version="0.2.0")

    # 5. Case-colliding duplicate zip entry
    dup_zip = tmp_path / "dup.zip"
    with zipfile.ZipFile(dup_zip, "w") as zf:
        zf.writestr("plugin.json", b"{}")
        zf.writestr("PLUGIN.JSON", b"{}")
    with pytest.raises(updater.PluginUpdateError, match="Duplicate or case-colliding"):
        updater.extract_and_verify_plugin_zip(dup_zip, tmp_path / "s5", expected_version="0.2.0")

    # 6. Windows reserved filename
    res_zip = tmp_path / "reserved.zip"
    with zipfile.ZipFile(res_zip, "w") as zf:
        zf.writestr("server/CON.py", b"x=1")
    with pytest.raises(updater.PluginUpdateError, match="reserved"):
        updater.extract_and_verify_plugin_zip(res_zip, tmp_path / "s6", expected_version="0.2.0")

    # 7. Streaming cumulative zip-bomb cap
    bomb_zip = tmp_path / "bomb.zip"
    big_chunk = b"A" * (64 * 1024)
    with zipfile.ZipFile(bomb_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for i in range(6):
            zf.writestr(f"pad_{i}.txt", big_chunk)
    monkeypatch.setattr(updater, "MAX_ZIP_TOTAL_BYTES", 128 * 1024)
    with pytest.raises(updater.PluginUpdateError, match="uncompressed limit"):
        updater.extract_and_verify_plugin_zip(bomb_zip, tmp_path / "s7", expected_version="0.2.0")

    # 8. Missing required file (hooks/readonly_guard.py)
    miss_zip = tmp_path / "miss.zip"
    with zipfile.ZipFile(miss_zip, "w") as zf:
        zf.writestr("plugin.json", b'{"version":"0.2.0"}')
    with pytest.raises(updater.PluginUpdateError, match="missing required files"):
        updater.extract_and_verify_plugin_zip(miss_zip, tmp_path / "s8", expected_version="0.2.0")


def test_sync_staged_rolls_back_on_mid_write_failure_and_ignores_traversal_in_old_managed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    outside_secret = tmp_path / "outside.txt"
    outside_secret.write_text("DO_NOT_TOUCH", encoding="utf-8")

    plugin_root = tmp_path / "plugin"
    _seed_managed_plugin_root(plugin_root, version="0.1.0")
    # Inject a malicious traversal path into existing RELEASE_METADATA.json managed_files
    meta_path = plugin_root / "RELEASE_METADATA.json"
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    meta["managed_files"].append("../outside.txt")
    meta_path.write_text(json.dumps(meta), encoding="utf-8")

    staging = tmp_path / "staging"
    zip_path = tmp_path / "rel.zip"
    _make_valid_release_zip(
        zip_path,
        version="0.2.0",
        extra_files={"server/src/financial_planner/brand_new_module.py": b"NEW = 1\n"},
    )
    updater.extract_and_verify_plugin_zip(zip_path, staging, expected_version="0.2.0")

    real_copy = updater._atomic_copy_file
    locked_target: Path | None = None
    calls = 0

    def flaky_copy(src: Path, dst: Path) -> None:
        nonlocal calls, locked_target
        # Once locked_target fails, simulate a persistent Windows file lock that would ALSO fail if rollback tried to touch it
        if locked_target is not None and dst == locked_target:
            raise PermissionError("Simulated persistent Windows file lock")
        calls += 1
        if calls == 5 and dst.is_relative_to(plugin_root):
            locked_target = dst
            raise PermissionError("Simulated persistent Windows file lock")
        real_copy(src, dst)

    monkeypatch.setattr(updater, "_atomic_copy_file", flaky_copy)
    rollback_dir = tmp_path / "rollback"
    with pytest.raises(PermissionError, match="Simulated persistent Windows file lock"):
        updater._sync_staged_into_plugin_root(staging, plugin_root, rollback_dir=rollback_dir)

    # Original files restored verbatim, newly created file cleaned up, outside file untouched!
    assert updater.read_installed_version(plugin_root) == "0.1.0"
    assert (plugin_root / "server/src/financial_planner/sample.py").read_text(encoding="utf-8") == 'VERSION = "0.1.0"\n'
    assert not (plugin_root / "server/src/financial_planner/brand_new_module.py").exists()
    assert outside_secret.read_text(encoding="utf-8") == "DO_NOT_TOUCH"
    assert not (rollback_dir / "outside.txt").exists()


@respx.mock
def test_git_checkout_mode_guards_dirty_and_branch_and_fetches_prebuilt_ui_without_node(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".git").mkdir()
    (repo / "plugin.json").write_text('{"name":"financial-planner","version":"0.1.0"}', encoding="utf-8")
    data_dir = tmp_path / "data"

    dl_base = f"https://github.com/{updater.GITHUB_REPO_OWNER}/{updater.GITHUB_REPO_NAME}/releases/download/v0.2.0"
    html_bytes = b"<!doctype html><html><body>Prebuilt Release UI v0.2.0</body></html>"
    html_sha = hashlib.sha256(html_bytes).hexdigest()

    respx.get(updater.GITHUB_LATEST_RELEASE_URL).mock(
        return_value=httpx.Response(
            200,
            json={
                "tag_name": "v0.2.0",
                "assets": [
                    {"name": "dashboard-v0.2.0.html", "browser_download_url": f"{dl_base}/dashboard-v0.2.0.html"},
                    {"name": "SHA256SUMS.txt", "browser_download_url": f"{dl_base}/SHA256SUMS.txt"},
                ],
            },
        )
    )
    respx.get(f"{dl_base}/SHA256SUMS.txt").mock(
        return_value=httpx.Response(200, text=f"{html_sha}  dashboard-v0.2.0.html\n")
    )
    respx.get(f"{dl_base}/dashboard-v0.2.0.html").mock(return_value=httpx.Response(200, content=html_bytes))

    # Pretend git exists, node/npm do NOT exist
    monkeypatch.setattr(updater.shutil, "which", lambda name: "/usr/bin/git" if name == "git" else None)

    def dirty_runner(cmd: Any, cwd: Path) -> subprocess.CompletedProcess[str]:
        if "rev-parse" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout=f"{repo}\n", stderr="")
        if "branch" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout="main\n", stderr="")
        if "status" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout=" M plugin.json\n", stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    with httpx.Client(follow_redirects=False) as client, pytest.raises(updater.PluginUpdateError, match="uncommitted"):
        updater.apply_plugin_update(data_dir, plugin_root=repo, http_client=client, runner=dirty_runner)

    def feature_branch_runner(cmd: Any, cwd: Path) -> subprocess.CompletedProcess[str]:
        if "rev-parse" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout=f"{repo}\n", stderr="")
        if "branch" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout="feat/test\n", stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    with httpx.Client(follow_redirects=False) as client, pytest.raises(updater.PluginUpdateError, match="branch"):
        updater.apply_plugin_update(data_dir, plugin_root=repo, http_client=client, runner=feature_branch_runner)

    def clean_pull_runner(cmd: Any, cwd: Path) -> subprocess.CompletedProcess[str]:
        if "rev-parse" in cmd and "--show-toplevel" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout=f"{repo}\n", stderr="")
        if "rev-parse" in cmd and "HEAD" in cmd:
            ver = updater.read_installed_version(repo)
            return subprocess.CompletedProcess(cmd, 0, stdout=("aaa111\n" if ver == "0.1.0" else "bbb222\n"), stderr="")
        if "remote" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout="https://github.com/karlhiramoto/financial-planner.git\n", stderr="")
        if "branch" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout="main\n", stderr="")
        if "status" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if "tag" in cmd and "--points-at" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout="v0.2.0-rc1\nv0.2.0\n", stderr="")
        if "pull" in cmd:
            (repo / "plugin.json").write_text('{"name":"financial-planner","version":"0.2.0"}', encoding="utf-8")
            return subprocess.CompletedProcess(cmd, 0, stdout="Updating aaa111..bbb222\n", stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    with httpx.Client(follow_redirects=False) as client:
        res = updater.apply_plugin_update(data_dir, plugin_root=repo, http_client=client, runner=clean_pull_runner)

    assert res["status"] == "updated"
    assert res["ui_updated"] is True
    assert res["ui_method"] == "prebuilt_release_html"
    assert (repo / updater.UI_BUNDLE_REL).read_bytes() == html_bytes


def test_marketplace_readonly_mode_never_writes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    plugin_root = tmp_path / "marketplace"
    plugin_root.mkdir()
    (plugin_root / "plugin.json").write_text('{"name":"financial-planner","version":"0.1.0"}', encoding="utf-8")
    monkeypatch.setattr(updater, "_is_dir_writable", lambda _p: False)

    res = updater.apply_plugin_update(tmp_path / "data", plugin_root=plugin_root)
    assert res["status"] == "managed_by_marketplace"
    assert res["restart_required"] is False


def test_mcp_tools_check_update_and_active_sync_block(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    mcp, runtime = create_server(data_dir=tmp_path, demo=False, secret_store=MemorySecretStore())

    # 1. Dry-check confirm=False never hits network or updater
    dry_res = asyncio.run(mcp.call_tool("update_plugin", {"confirm": False}))
    assert dry_res.structured_content["status"] == "confirmation_required"

    # 2. Active sync lease blocks update_plugin(confirm=True) and app_install_plugin_update
    with runtime.sync_lease():
        with pytest.raises(Exception, match="sync"):
            asyncio.run(mcp.call_tool("update_plugin", {"confirm": True}))
        with pytest.raises(Exception, match="sync"):
            asyncio.run(mcp.call_tool("app_install_plugin_update", {}))

    # 3. app_save_profile_settings persists auto_check_updates strictly as bool (defaults to True)
    #    and Live Mode dashboard payloads surface plugin_version + should_auto_check accurately.
    assert runtime.live_profile.auto_check_updates is True
    live_open = asyncio.run(mcp.call_tool("open_financial_dashboard", {"tab": "overview"}))
    assert live_open.structured_content["plugin_version"] == updater.PACKAGE_VERSION
    assert live_open.structured_content["plugin_update"]["should_auto_check"] is True
    live_state = asyncio.run(mcp.call_tool("app_get_dashboard_state", {"tab": "overview", "filters": {}}))
    assert live_state.structured_content["plugin_version"] == updater.PACKAGE_VERSION
    assert live_state.structured_content["plugin_update"]["should_auto_check"] is True

    save_off = asyncio.run(
        mcp.call_tool("app_save_profile_settings", {"section": "general", "payload": {"auto_check_updates": False}})
    )
    assert save_off.structured_content["status"] == "saved"
    assert runtime.live_profile.auto_check_updates is False
    live_state_off = asyncio.run(mcp.call_tool("app_get_dashboard_state", {"tab": "overview", "filters": {}}))
    assert live_state_off.structured_content["plugin_update"]["should_auto_check"] is False

    save_res = asyncio.run(
        mcp.call_tool("app_save_profile_settings", {"section": "general", "payload": {"auto_check_updates": True}})
    )
    assert save_res.structured_content["status"] == "saved"
    assert runtime.live_profile.auto_check_updates is True
    with pytest.raises(Exception, match="boolean"):
        asyncio.run(
            mcp.call_tool("app_save_profile_settings", {"section": "general", "payload": {"auto_check_updates": "yes"}})
        )

    # 4. check_plugin_updates & app_check_plugin_updates delegate cleanly
    fake_status = {
        "current_version": "0.1.0",
        "running_version": "0.1.0",
        "install_mode": "release_managed",
        "can_self_update": True,
        "auto_check_updates": True,
        "ui_bundle_present": True,
        "last_checked_at": "2026-12-19T12:00:00Z",
        "latest_version": "0.2.0",
        "latest_tag": "v0.2.0",
        "update_available": True,
        "release_url": "https://github.com/karlhiramoto/financial-planner/releases/tag/v0.2.0",
        "release_notes": "New release",
        "published_at": "2026-12-19T12:00:00Z",
        "pending_restart_version": None,
        "should_auto_check": False,
        "cached": False,
    }
    monkeypatch.setattr("financial_planner.tools.updates.check_for_updates", lambda *_a, **_kw: dict(fake_status))
    check_res = asyncio.run(mcp.call_tool("check_plugin_updates", {"force": True}))
    assert check_res.structured_content["update_available"] is True
    app_check_res = asyncio.run(mcp.call_tool("app_check_plugin_updates", {"force": True}))
    assert app_check_res.structured_content["plugin_update"]["latest_version"] == "0.2.0"


@respx.mock
def test_http_404_api_redirect_pinning_and_downgrade_checks(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plugin_root = tmp_path / "plugin"
    data_dir = tmp_path / "data"
    _seed_managed_plugin_root(plugin_root, version="0.3.0")

    # Stale pending_restart_version ("0.2.0" != disk "0.3.0") is cleared cleanly
    updater._save_update_state(data_dir, {"pending_restart_version": "0.2.0"})
    monkeypatch.setattr(updater, "PACKAGE_VERSION", "0.3.0")
    assert updater.get_cached_update_status(data_dir, plugin_root=plugin_root)["pending_restart_version"] is None

    # HTTP 404 clears etag/assets and returns clean message
    respx.get(updater.GITHUB_LATEST_RELEASE_URL).mock(return_value=httpx.Response(404))
    with httpx.Client(follow_redirects=False) as client:
        st404 = updater.check_for_updates(data_dir, plugin_root=plugin_root, force=True, http_client=client)
    assert st404["latest_version"] is None
    assert "No published GitHub Releases" in st404["message"]

    # API redirect on api.github.com to another repo is rejected
    respx.get(updater.GITHUB_LATEST_RELEASE_URL).mock(
        return_value=httpx.Response(
            302,
            headers={"Location": "https://api.github.com/repos/attacker/evil/releases/latest"},
        )
    )
    with httpx.Client(follow_redirects=False) as client, pytest.raises(updater.PluginUpdateError, match="outside"):
        updater.check_for_updates(data_dir, plugin_root=plugin_root, force=True, http_client=client)

    # Conflicting duplicate checksums in SHA256SUMS.txt are rejected
    with pytest.raises(updater.PluginUpdateError, match="conflicting checksums"):
        updater.parse_sha256sums(f"{'a' * 64}  x.zip\n{'b' * 64}  x.zip\n")

    # Downgrade target_version is rejected
    respx.get(updater.GITHUB_LATEST_RELEASE_URL).mock(
        return_value=httpx.Response(200, json={"tag_name": "v0.3.0", "assets": []})
    )
    with httpx.Client(follow_redirects=False) as client, pytest.raises(updater.PluginUpdateError, match="downgrade"):
        updater.apply_plugin_update(data_dir, plugin_root=plugin_root, target_version="0.2.0", http_client=client)


def test_demo_mode_update_block_lease_exclusion_and_post_update_restart_lock(tmp_path: Path) -> None:
    # Demo mode blocks update_plugin, app_install_plugin_update, AND plugin_update_lease() under _lifecycle_lock
    mcp_demo, runtime_demo = create_server(data_dir=tmp_path / "demo_d", demo=True, secret_store=MemorySecretStore())
    with pytest.raises(Exception, match="Demo Mode"):
        asyncio.run(mcp_demo.call_tool("update_plugin", {"confirm": True}))
    with pytest.raises(Exception, match="Demo Mode"):
        asyncio.run(mcp_demo.call_tool("app_install_plugin_update", {}))
    with pytest.raises(ValueError, match="Demo Mode"):
        with runtime_demo.plugin_update_lease():
            pass

    # Live runtime plugin_update_lease blocks sync_lease, assert_no_active_sync, and nested plugin_update_lease
    mcp_live, runtime_live = create_server(data_dir=tmp_path / "live_d", demo=False, secret_store=MemorySecretStore())
    with runtime_live.plugin_update_lease():
        with pytest.raises(RuntimeError, match="plugin update is in progress"):
            with runtime_live.sync_lease():
                pass
        with pytest.raises(RuntimeError, match="plugin update is in progress"):
            runtime_live.assert_no_active_sync("switch_data_mode")
        with pytest.raises(RuntimeError, match="already in progress"):
            with runtime_live.plugin_update_lease():
                pass

    # After an on-disk update requiring restart, write & update leases refuse until restart while read-only tools still work
    runtime_live.mark_restart_required("0.2.0")
    with pytest.raises(RuntimeError, match="Restart 'financial-planner_planner'"):
        with runtime_live.sync_lease():
            pass
    with pytest.raises(RuntimeError, match="Restart 'financial-planner_planner'"):
        runtime_live.assert_no_active_sync("import_database_backup")
    with pytest.raises(RuntimeError, match="Restart 'financial-planner_planner'"):
        with runtime_live.plugin_update_lease():
            pass
    conn_res = asyncio.run(mcp_live.call_tool("get_connections_status", {}))
    assert "institutions" in conn_res.structured_content


def test_non_utf8_state_and_manifest_never_crash_connections_payload(tmp_path: Path) -> None:
    plugin_root = tmp_path / "plugin"
    data_dir = tmp_path / "data"
    _seed_managed_plugin_root(plugin_root, version="0.1.0")
    data_dir.mkdir(parents=True, exist_ok=True)
    # Write binary/non-UTF-8 bytes into update_state.json and plugin.json
    (data_dir / updater.UPDATE_STATE_FILENAME).write_bytes(b"\xff\xfe\x00invalid")
    (plugin_root / "plugin.json").write_bytes(b"\xff\xfe\x00invalid")

    st = updater.get_cached_update_status(data_dir, plugin_root=plugin_root)
    assert st["current_version"] == updater.PACKAGE_VERSION

    # Full MCP connections payload still succeeds cleanly with non-UTF-8 update_state.json
    mcp, _rt = create_server(data_dir=data_dir, demo=False, secret_store=MemorySecretStore())
    conn_res = asyncio.run(mcp.call_tool("get_connections_status", {}))
    assert conn_res.structured_content["plugin_update"] is not None


def test_zip_ntfs_ads_csp_and_case_only_rename_survival(tmp_path: Path) -> None:
    with pytest.raises(updater.PluginUpdateError, match="Unsafe path segment"):
        updater._safe_zip_member_path("plugin.json:ads")
    with pytest.raises(updater.PluginUpdateError, match="Windows reserved"):
        updater._safe_zip_member_path("CON .txt")
    for bad_html in (
        b'<!doctype html><html><head><meta http-equiv="refresh" content="0;https://evil.example"></head></html>',
        b'<!doctype html><html><body><iframe srcdoc="<script src=https://evil.example/x.js></script>"></iframe></body></html>',
        b'<!doctype html><html><body><svg><script href="https://evil.example/x.js"></script></svg></body></html>',
    ):
        with pytest.raises(updater.PluginUpdateError, match="CSP"):
            updater._verify_dashboard_html_bytes(bad_html)

    # Case-only file rename across releases preserves newly staged file on case-insensitive filesystems
    case_root = tmp_path / "case_root"
    _seed_managed_plugin_root(case_root, version="0.1.0")
    old_case = case_root / "server/src/financial_planner/Notes.py"
    old_case.write_text("OLD = 1\n", encoding="utf-8")
    meta_c = json.loads((case_root / "RELEASE_METADATA.json").read_text(encoding="utf-8"))
    meta_c["managed_files"].append("server/src/financial_planner/Notes.py")
    (case_root / "RELEASE_METADATA.json").write_text(json.dumps(meta_c), encoding="utf-8")

    case_zip = tmp_path / "case_v2.zip"
    _make_valid_release_zip(
        case_zip,
        version="0.2.0",
        extra_files={"server/src/financial_planner/notes.py": b"NEW = 2\n"},
    )
    case_staging = tmp_path / "case_staging"
    updater.extract_and_verify_plugin_zip(case_zip, case_staging, expected_version="0.2.0")
    updater._sync_staged_into_plugin_root(case_staging, case_root, rollback_dir=tmp_path / "case_rb")
    assert (case_root / "server/src/financial_planner/notes.py").read_text(encoding="utf-8") == "NEW = 2\n"


def test_rollback_failure_preserves_backup_directory_on_disk(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plugin_root = tmp_path / "plugin"
    _seed_managed_plugin_root(plugin_root, version="0.1.0")
    staging = tmp_path / "staging"
    zip_path = tmp_path / "rel.zip"
    _make_valid_release_zip(zip_path, version="0.2.0")
    updater.extract_and_verify_plugin_zip(zip_path, staging, expected_version="0.2.0")

    real_copy = updater._atomic_copy_file
    calls = 0

    def fail_mid_and_on_restore(src: Path, dst: Path) -> None:
        nonlocal calls
        calls += 1
        # Allow first 2 writes to succeed, then fail subsequent writes AND rollback restores
        if calls >= 3:
            raise PermissionError("Simulated locked file on write and restore")
        real_copy(src, dst)

    monkeypatch.setattr(updater, "_atomic_copy_file", fail_mid_and_on_restore)
    failed_parent = tmp_path / "preserved_cache"
    failed_parent.mkdir()
    with pytest.raises(updater.PluginUpdateError, match="Original file backups preserved at:"):
        updater._sync_staged_into_plugin_root(
            staging,
            plugin_root,
            rollback_dir=tmp_path / "ephemeral_rb",
            failed_rollback_parent=failed_parent,
        )
    preserved_dirs = list(failed_parent.glob("failed-rollback-*"))
    assert len(preserved_dirs) == 1
    assert (preserved_dirs[0] / "plugin.json").is_file()


@respx.mock
def test_git_checkout_untagged_head_api_outage_resilience_and_boot_restart_marker(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "git_untagged"
    repo.mkdir()
    (repo / ".git").mkdir()
    (repo / "plugin.json").write_text('{"name":"financial-planner","version":"0.1.0"}', encoding="utf-8")
    existing_ui = repo / updater.UI_BUNDLE_REL
    existing_ui.parent.mkdir(parents=True, exist_ok=True)
    existing_ui.write_bytes(b"<!doctype html><html><body>Existing Local UI</body></html>")
    data_dir = tmp_path / "data"

    # Explicit target_version is rejected before network
    with pytest.raises(updater.PluginUpdateError, match="release-managed"):
        updater.apply_plugin_update(data_dir, plugin_root=repo, target_version="0.2.0")

    # Simulate GitHub API 403 rate limit AND no Node.js AND untagged HEAD ahead of last tag (version unchanged at 0.1.0)
    respx.get(updater.GITHUB_LATEST_RELEASE_URL).mock(return_value=httpx.Response(403))
    monkeypatch.setattr(updater.shutil, "which", lambda name: "/usr/bin/git" if name == "git" else None)
    monkeypatch.setattr(updater, "PACKAGE_VERSION", "0.1.0")
    pulled = False

    def untagged_runner(cmd: Any, cwd: Path) -> subprocess.CompletedProcess[str]:
        nonlocal pulled
        if "rev-parse" in cmd and "--show-toplevel" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout=f"{repo}\n", stderr="")
        if "rev-parse" in cmd and "HEAD" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout=("bbbb2222cccc\n" if pulled else "aaaa11110000\n"), stderr="")
        if "remote" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout="https://github.com/karlhiramoto/financial-planner.git\n", stderr="")
        if "branch" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout="main\n", stderr="")
        if "status" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if "pull" in cmd:
            pulled = True
            return subprocess.CompletedProcess(cmd, 0, stdout="Updating aaaa1111..bbbb2222\n", stderr="")
        if "tag" in cmd and "--points-at" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    with httpx.Client(follow_redirects=False) as client:
        res = updater.apply_plugin_update(data_dir, plugin_root=repo, http_client=client, runner=untagged_runner)

    # Git pull succeeded despite 403 API failure; untagged HEAD kept existing UI instead of installing mismatched release HTML
    assert res["status"] == "updated"
    assert res["restart_required"] is True
    assert res["ui_updated"] is False
    assert res["ui_method"] == "skipped_untagged_head"
    assert existing_ui.read_bytes() == b"<!doctype html><html><body>Existing Local UI</body></html>"
    assert any("metadata check failed" in w for w in res.get("warnings", []))

    # Restart reminder persists across subsequent refreshes during the same server boot
    cached = updater.get_cached_update_status(data_dir, plugin_root=repo)
    assert cached["pending_restart_version"] == "0.1.0 (bbbb222)"

    # Simulated server restart (new _PROCESS_BOOT_ID) clears the boot-scoped restart reminder automatically
    monkeypatch.setattr(updater, "_PROCESS_BOOT_ID", "new-boot-id-after-restart")
    after_restart = updater.get_cached_update_status(data_dir, plugin_root=repo)
    assert after_restart["pending_restart_version"] is None


def test_default_command_runner_timeout_conversion(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen_timeouts: list[int] = []

    def _raise_timeout(*_a: Any, **kw: Any) -> Any:
        seen_timeouts.append(int(kw["timeout"]))
        raise subprocess.TimeoutExpired(cmd=["cmd"], timeout=kw["timeout"])

    monkeypatch.setattr(updater.subprocess, "run", _raise_timeout)
    with pytest.raises(updater.PluginUpdateError, match="180 seconds"):
        updater._default_command_runner(["git", "pull"], tmp_path)
    with pytest.raises(updater.PluginUpdateError, match="600 seconds"):
        updater._default_command_runner(["python", str(tmp_path / "rebuild.py"), "--ui-only"], tmp_path)
    assert seen_timeouts == [180, 600]


def test_connections_only_backup_preserves_auto_check_updates() -> None:
    from financial_planner.backup import _merge_profiles_for_connections_only
    from financial_planner.profile import UserProfile

    current = UserProfile(auto_check_updates=False)
    imported = UserProfile(auto_check_updates=True)
    merged = _merge_profiles_for_connections_only(current, imported, apply_preferences=False)
    assert merged.auto_check_updates is True


def test_existing_profile_with_auto_check_updates_false_is_preserved(tmp_path: Path) -> None:
    """An existing profile.yaml with auto_check_updates: false must stay false and suppress should_auto_check."""
    from financial_planner.main import create_server
    from financial_planner.profile import UserProfile, load_profile, save_profile
    from financial_planner.secrets import MemorySecretStore

    save_profile(tmp_path, UserProfile(auto_check_updates=False))
    loaded = load_profile(tmp_path)
    assert loaded.auto_check_updates is False

    mcp, runtime = create_server(data_dir=tmp_path, demo=False, secret_store=MemorySecretStore())
    assert runtime.live_profile.auto_check_updates is False
    state = asyncio.run(mcp.call_tool("app_get_dashboard_state", {"tab": "overview", "filters": {}}))
    assert state.structured_content["plugin_update"]["auto_check_updates"] is False
    assert state.structured_content["plugin_update"]["should_auto_check"] is False


def test_prewarm_runtime_venv_uses_frozen_no_install_project_and_handles_failures(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Updater pre-warms existing venvs with `--frozen --no-dev --inexact --no-install-project` and never fails updates."""
    plugin_root = tmp_path / "plugin"
    (plugin_root / "server").mkdir(parents=True)
    (plugin_root / "server" / "pyproject.toml").write_text('[project]\nname="financial-planner-mcp"\n', encoding="utf-8")
    (plugin_root / "server" / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    data_dir = tmp_path / "plugin_data"
    monkeypatch.delenv("UV_PROJECT_ENVIRONMENT", raising=False)
    monkeypatch.setattr(updater, "_find_uv_binary", lambda: "/opt/homebrew/bin/uv")

    # 1. No existing pyvenv.cfg -> silent no-op (never creates a stray venv)
    ran: list[list[str]] = []

    def tracking_runner(cmd: Any, cwd: Path) -> subprocess.CompletedProcess[str]:
        ran.append([str(c) for c in cmd])
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    ok_noop, warn_noop = updater._prewarm_runtime_venv(
        plugin_root,
        data_dir,
        install_mode="release_managed",
        runner=tracking_runner,
    )
    assert ok_noop is False
    assert warn_noop is None
    assert ran == []

    # 2. Existing release_managed venv -> pre-warms with `--frozen --no-dev --inexact --no-install-project`
    (data_dir / "venv").mkdir(parents=True)
    (data_dir / "venv" / "pyvenv.cfg").write_text("home = /usr/bin\n", encoding="utf-8")
    ok_sync, warn_sync = updater._prewarm_runtime_venv(
        plugin_root,
        data_dir,
        install_mode="release_managed",
        runner=tracking_runner,
    )
    assert ok_sync is True
    assert warn_sync is None
    assert ran == [
        [
            "/opt/homebrew/bin/uv",
            "--directory",
            str(plugin_root / "server"),
            "sync",
            "--frozen",
            "--no-dev",
            "--inexact",
            "--no-install-project",
        ]
    ]

    # 3. git_checkout resolves server/.venv, UV_PROJECT_ENVIRONMENT overrides it, and `${PLUGIN_DATA}` placeholder is ignored
    (plugin_root / "server" / ".venv").mkdir(parents=True)
    (plugin_root / "server" / ".venv" / "pyvenv.cfg").write_text("home = /usr/bin\n", encoding="utf-8")
    assert updater._resolve_existing_runtime_venv(
        plugin_root, data_dir, install_mode="git_checkout"
    ) == (plugin_root / "server" / ".venv").resolve()

    custom_venv = tmp_path / "custom_env"
    custom_venv.mkdir()
    (custom_venv / "pyvenv.cfg").write_text("home = /usr/bin\n", encoding="utf-8")
    monkeypatch.setenv("UV_PROJECT_ENVIRONMENT", str(custom_venv))
    assert updater._resolve_existing_runtime_venv(
        plugin_root, data_dir, install_mode="git_checkout"
    ) == custom_venv.resolve()

    monkeypatch.setenv("UV_PROJECT_ENVIRONMENT", "${PLUGIN_DATA}/venv")
    assert updater._resolve_existing_runtime_venv(
        plugin_root, data_dir, install_mode="release_managed"
    ) == (data_dir / "venv").resolve()
    monkeypatch.delenv("UV_PROJECT_ENVIRONMENT", raising=False)

    # 4. Non-zero sync redacts email-as-username, uppercase scheme, and secret straddling the 300-char boundary BEFORE truncation,
    #    falls back to stdout when stderr is whitespace-only, and preserves query-string `@` parameters.
    boundary_msg = "x" * 285 + "HTTPS://alice@corp.example:topsecret@mirror.example/pyyaml.whl?contact=a@b"

    def failing_runner(cmd: Any, cwd: Path) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(cmd, 1, stdout=boundary_msg, stderr="   \n")

    ok_fail, warn_fail = updater._prewarm_runtime_venv(
        plugin_root,
        data_dir,
        install_mode="release_managed",
        runner=failing_runner,
    )
    assert ok_fail is False
    assert warn_fail is not None
    assert "topsecret" not in warn_fail
    assert "HTTPS://***@" in warn_fail
    assert updater._redact_git_output("https://mirror.example/simple?email=a@b") == "https://mirror.example/simple?email=a@b"

    # 5. Missing `uv` and runner timeout/OSError degrade cleanly into non-fatal warnings
    monkeypatch.setattr(updater, "_find_uv_binary", lambda: None)
    ok_missing, warn_missing = updater._prewarm_runtime_venv(
        plugin_root, data_dir, install_mode="release_managed", runner=tracking_runner
    )
    assert ok_missing is False and warn_missing is not None and "`uv`" in warn_missing

    monkeypatch.setattr(updater, "_find_uv_binary", lambda: "/opt/homebrew/bin/uv")

    def raising_runner(cmd: Any, cwd: Path) -> subprocess.CompletedProcess[str]:
        raise updater.PluginUpdateError("Update command 'uv' timed out after 180 seconds.")

    ok_to, warn_to = updater._prewarm_runtime_venv(
        plugin_root, data_dir, install_mode="release_managed", runner=raising_runner
    )
    assert ok_to is False and warn_to is not None and "timed out" in warn_to

    # 6. Default runner uses distinct VENV_PREWARM_TIMEOUT_SECONDS, sets UV_PROJECT_ENVIRONMENT/UV_NO_PROGRESS, and strips VIRTUAL_ENV
    seen_env: dict[str, str] = {}
    monkeypatch.setattr(updater, "VENV_PREWARM_TIMEOUT_SECONDS", 245)
    monkeypatch.setenv("VIRTUAL_ENV", "/unrelated/active/venv")

    def fake_subproc_run(cmd: Any, **kw: Any) -> subprocess.CompletedProcess[str]:
        seen_env.update(kw["env"])
        assert kw["timeout"] == 245
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(updater.subprocess, "run", fake_subproc_run)
    ok_default, warn_default = updater._prewarm_runtime_venv(
        plugin_root,
        data_dir,
        install_mode="release_managed",
        runner=updater._default_command_runner,
    )
    assert ok_default is True
    assert warn_default is None
    assert seen_env["UV_PROJECT_ENVIRONMENT"] == str((data_dir / "venv").resolve())
    assert seen_env["UV_NO_PROGRESS"] == "1"
    assert "VIRTUAL_ENV" not in seen_env
