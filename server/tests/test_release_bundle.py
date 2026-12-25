"""Tests for scripts/build_release_bundle.py, scripts/install_plugin.py, rebuild.py --fetch-ui, and read-only PLUGIN_ROOT."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import shutil
import stat
import subprocess
import sys
import zipfile
from pathlib import Path
from typing import Any

import pytest

from financial_planner import updater
from financial_planner._data_dir import resolve_data_dir
from financial_planner.constants import HOST_MODES

REPO_ROOT = Path(__file__).resolve().parents[2]


def _load_script(rel_path: str, module_name: str) -> Any:
    script_path = REPO_ROOT / rel_path
    spec = importlib.util.spec_from_file_location(module_name, script_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = mod
    spec.loader.exec_module(mod)
    return mod


def _make_mini_repo(root: Path, *, version: str = "0.2.0") -> None:
    files: dict[str, str] = {
        "plugin.json": json.dumps(
            {
                "name": "financial-planner",
                "displayName": "Financial Planner",
                "version": version,
                "description": "Local-first wealth planner",
                "author": {"name": "Test Author"},
                "repository": {"type": "git", "url": "https://github.com/karlhiramoto/financial-planner"},
            }
        ),
        ".claude-plugin/plugin.json": json.dumps({"name": "financial-planner", "version": version}),
        "mcp_config.json": json.dumps(
            {
                "mcpServers": {
                    "planner": {
                        "command": "uv",
                        "args": [
                            "run",
                            "--no-project",
                            "--no-config",
                            "--quiet",
                            "python",
                            "-I",
                            "${PLUGIN_ROOT}/scripts/launch_mcp.py",
                            "--plugin-root",
                            "${PLUGIN_ROOT}",
                            "--data-dir",
                            "${PLUGIN_DATA}",
                        ],
                        "env": {
                            "PYTHONUTF8": "1",
                            "PYTHONDONTWRITEBYTECODE": "1",
                            "UV_COMPILE_BYTECODE": "1",
                            "UV_NO_PROGRESS": "1",
                        },
                    }
                }
            }
        ),
        "hooks.json": json.dumps({"financial-readonly-guard": {"PreToolUse": []}}),
        "README.md": "# Financial Planner\n",
        "LICENSE": "Apache License Version 2.0\n",
        "AGENTS.md": "# Contributor docs (must be excluded from release zip)\n",
        "assets/logo.svg": "<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 128 128'></svg>\n",
        "rules/AGENTS.md": "# Runtime guardrails\n",
        "skills/demo-skill/SKILL.md": "---\nname: demo-skill\ndescription: demo\n---\n# Demo\n",
        "hooks/readonly_guard.py": "print('{}')\n",
        "hooks/session_rules.py": "print('{}')\n",
        "server/pyproject.toml": f'[project]\nname = "financial-planner-mcp"\nversion = "{version}"\n',
        "server/uv.lock": "version = 1\n",
        "server/src/financial_planner/__init__.py": f'__version__ = "{version}"\n',
        "server/src/financial_planner/constants.py": "SERVER_API_VERSION = 14\n",
        "server/src/financial_planner/main.py": "def cli() -> None:\n    pass\n",
        "server/src/financial_planner/ui_dist/dashboard.html": "<!doctype html><html><body><p>Built UI</p></body></html>",
        "server/tests/test_dummy.py": "def test_ok(): assert True\n",
        "scripts/launch_mcp.py": "print('launcher')\n",
        "scripts/install_plugin.py": "print('installer')\n",
        "ui/package.json": '{"name": "ui"}\n',
    }
    for rel, content in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")


def test_build_release_bundle_and_roundtrip_install(tmp_path: Path) -> None:
    bundler = _load_script("scripts/build_release_bundle.py", "fp_build_release_bundle_test")
    installer = _load_script("scripts/install_plugin.py", "fp_install_plugin_test")

    mini_repo = tmp_path / "repo"
    _make_mini_repo(mini_repo, version="0.2.0")
    out_dir = tmp_path / "dist"

    res = bundler.build_release_bundle(
        mini_repo,
        output_dir=out_dir,
        expect_tag="v0.2.0",
        commit_sha="deadbeef",
        built_at="2026-12-19T12:00:00Z",
    )
    assert res.zip_path.is_file()
    assert res.dashboard_path.is_file()
    assert res.checksums_path.is_file()
    assert (out_dir / "install_plugin.py").is_file()
    assert "install_plugin.py" in res.checksums_path.read_text(encoding="utf-8")

    # Verify excluded dev/docs files are NOT inside the release zip & raw zip carries install_source="release_archive"
    with zipfile.ZipFile(res.zip_path, "r") as zf:
        names = set(zf.namelist())
        assert "plugin.json" in names
        assert "RELEASE_METADATA.json" in names
        assert json.loads(zf.read("RELEASE_METADATA.json").decode("utf-8"))["install_source"] == "release_archive"
        assert "server/src/financial_planner/ui_dist/dashboard.html" in names
        assert "scripts/launch_mcp.py" in names
        assert "scripts/install_plugin.py" not in names
        assert "AGENTS.md" not in names
        assert "ui/package.json" not in names
        assert "server/tests/test_dummy.py" not in names

    # Verify install_plugin.py round-trip with mocked HTTPS fetches & plugins.json collision detection
    zip_bytes = res.zip_path.read_bytes()
    sums_bytes = res.checksums_path.read_bytes()
    dl_base = "https://github.com/karlhiramoto/financial-planner/releases/download/v0.2.0"
    api_payload = json.dumps(
        {
            "tag_name": "v0.2.0",
            "assets": [
                {"name": res.zip_path.name, "browser_download_url": f"{dl_base}/{res.zip_path.name}"},
                {"name": "SHA256SUMS.txt", "browser_download_url": f"{dl_base}/SHA256SUMS.txt"},
            ],
        }
    ).encode("utf-8")

    def fake_fetch(url: str, *, allowed_hosts: Any, max_bytes: int = 0) -> bytes:
        installer.validate_https_url(url, allowed_hosts)
        if url.endswith("/releases/latest"):
            return api_payload
        if url.endswith("SHA256SUMS.txt"):
            return sums_bytes
        if url.endswith(res.zip_path.name):
            return zip_bytes
        raise AssertionError(f"Unexpected URL: {url}")

    plugins_json = tmp_path / "plugins.json"
    other_parent = (tmp_path / "dev_parent").resolve()
    plugins_json.write_text(
        json.dumps({"entries": [{"path": other_parent.as_posix(), "include_only": ["financial-planner"]}]}),
        encoding="utf-8",
    )

    install_target = tmp_path / "installed" / "financial-planner"
    install_res = installer.install_from_release(
        target_dir=install_target,
        fetch_bytes=fake_fetch,
        plugins_json_path=plugins_json,
    )
    assert install_res["status"] == "installed"
    assert install_res["installed_version"] == "0.2.0"
    assert install_res["collision_warning"] is not None
    assert (install_target / "RELEASE_METADATA.json").is_file()
    assert (install_target / "server/src/financial_planner/ui_dist/dashboard.html").is_file()


def test_desktop_extension_wraps_the_same_files_with_a_generated_manifest(tmp_path: Path) -> None:
    """The `.mcpb` is the plugin zip plus `manifest.json`: no second copy of the server or dashboard."""
    bundler = _load_script("scripts/build_release_bundle.py", "fp_build_release_bundle_mcpb")
    mini_repo = tmp_path / "repo"
    _make_mini_repo(mini_repo, version="0.2.0")
    res = bundler.build_release_bundle(mini_repo, output_dir=tmp_path / "out", commit_sha="a" * 40)
    assert res.mcpb_path.name == "financial-planner-v0.2.0.mcpb"
    with zipfile.ZipFile(res.zip_path) as plugin, zipfile.ZipFile(res.mcpb_path) as mcpb:
        plugin_files = {n: plugin.read(n) for n in plugin.namelist()}
        mcpb_files = {n: mcpb.read(n) for n in mcpb.namelist()}
    manifest = json.loads(mcpb_files.pop("manifest.json"))
    assert mcpb_files == plugin_files
    assert not (mini_repo / "manifest.json").exists()

    plugin_json = json.loads((mini_repo / "plugin.json").read_text(encoding="utf-8"))
    assert manifest["manifest_version"] == "0.4"
    assert (manifest["name"], manifest["display_name"], manifest["version"]) == (
        plugin_json["name"],
        plugin_json["displayName"],
        "0.2.0",
    )
    assert manifest["license"] == "Apache-2.0"
    assert manifest["repository"] == plugin_json["repository"]
    assert manifest["compatibility"] == {
        "platforms": ["darwin", "win32", "linux"],
        "runtimes": {"python": ">=3.12"},
    }
    assert manifest["server"]["type"] == "uv"
    assert manifest["server"]["entry_point"] in mcpb_files
    mcp_cfg = manifest["server"]["mcp_config"]
    assert mcp_cfg["command"] == "uv"
    args = mcp_cfg["args"]
    assert args == [
        "--directory",
        "${__dirname}/server",
        "--project",
        "${__dirname}/server",
        "run",
        "--frozen",
        "--no-config",
        "financial-planner-mcp",
        "--host-mode",
        "claude-desktop",
    ]
    assert args[args.index("--host-mode") + 1] in HOST_MODES
    assert manifest["user_config"]["data_dir"]["type"] == "directory"
    assert manifest["user_config"]["data_dir"]["required"] is False
    env = mcp_cfg["env"]
    assert env["PYTHONUTF8"] == "1"
    assert env["PYTHONDONTWRITEBYTECODE"] == "1"
    assert env["UV_COMPILE_BYTECODE"] == "1"
    assert env["UV_NO_PROGRESS"] == "1"
    for zeroed in ("UV_NO_SYNC", "UV_NO_PROJECT", "UV_LOCKED", "UV_ACTIVE"):
        assert env[zeroed] == "0", f"{zeroed} must override inherited shell flags"
    for inherited in ("UV_PROJECT_ENVIRONMENT", "VIRTUAL_ENV", "PYTHONPATH", "PYTHONHOME", "PLUGIN_ROOT", "PLUGIN_DATA"):
        assert env[inherited] == "", f"{inherited} must not leak into the extension's own virtualenv"
    assert "UV_PROJECT" not in env, "uv refuses to start when UV_PROJECT is empty"
    assert env["FINANCIAL_PLANNER_DATA_DIR"] == "${user_config.data_dir}"
    sums = res.checksums_path.read_text(encoding="utf-8")
    assert f"{hashlib.sha256(res.mcpb_path.read_bytes()).hexdigest()}  {res.mcpb_path.name}\n" in sums

    # Unpacked `.mcpb` classifies as marketplace_readonly and unexpanded `${user_config.data_dir}` falls back cleanly.
    unpacked = tmp_path / "unpacked_mcpb"
    with zipfile.ZipFile(res.mcpb_path) as zf:
        zf.extractall(unpacked)
    assert updater.detect_install_mode(unpacked) == "marketplace_readonly"
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    resolved_dir, reason = resolve_data_dir(
        None,
        plugin_root=unpacked,
        env={"FINANCIAL_PLANNER_DATA_DIR": env["FINANCIAL_PLANNER_DATA_DIR"]},
        platform="linux",
        home=fake_home,
    )
    assert reason == "not set"
    assert resolved_dir == (fake_home / ".local" / "share" / "financial-planner").resolve()

    # `--verify-only` validates the generated `.mcpb` manifest (including `entry_point` existence).
    (mini_repo / "server" / "src" / "financial_planner" / "main.py").unlink()
    with pytest.raises(bundler.ReleaseBundleError, match="entry_point"):
        bundler.build_release_bundle(mini_repo, output_dir=tmp_path / "out_verify", verify_only=True)


def test_build_release_bundle_packages_readme_screenshots_and_rejects_broken_asset_refs(tmp_path: Path) -> None:
    """Release zip must package README-referenced PNG screenshots under assets/screenshots/ and reject broken/unsafe assets."""
    bundler = _load_script("scripts/build_release_bundle.py", "fp_build_release_bundle_assets")
    mini_repo = tmp_path / "repo_assets"
    _make_mini_repo(mini_repo, version="0.2.0")
    (mini_repo / "README.md").write_text(
        "# Financial Planner\n"
        '<img src="./assets/logo.svg" />\n'
        '<img SRC="./assets/screenshots/overview.png#gh-dark-mode-only" />\n'
        '![Analyst](assets/screenshots/analyst.png?raw=true "Analyst tab")\n'
        "[Tax screenshot](./assets/screenshots/tax.png)\n",
        encoding="utf-8",
    )

    # 1. Missing README-referenced screenshots (HTML + fragment, Markdown + query + title, Markdown link) fail loudly
    with pytest.raises(bundler.ReleaseBundleError, match="missing from release bundle") as exc_missing:
        bundler.build_release_bundle(mini_repo, output_dir=tmp_path / "out_missing", expect_tag="v0.2.0")
    for expected_missing in (
        "assets/screenshots/overview.png",
        "assets/screenshots/analyst.png",
        "assets/screenshots/tax.png",
    ):
        assert expected_missing in str(exc_missing.value)

    # 2. Providing valid PNGs under assets/screenshots/ succeeds and packages them inside the zip
    ss_dir = mini_repo / "assets" / "screenshots"
    ss_dir.mkdir(parents=True, exist_ok=True)
    png_bytes = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"
    for fname in ("overview.png", "analyst.png", "tax.png"):
        (ss_dir / fname).write_bytes(png_bytes)
    res = bundler.build_release_bundle(mini_repo, output_dir=tmp_path / "out_ok", expect_tag="v0.2.0")
    with zipfile.ZipFile(res.zip_path, "r") as zf:
        names = set(zf.namelist())
        for fname in ("overview.png", "analyst.png", "tax.png"):
            assert f"assets/screenshots/{fname}" in names
            assert zf.read(f"assets/screenshots/{fname}") == png_bytes

    # 3. Disguised text file named `*.png` (missing PNG magic header) is rejected so secrets cannot bypass zero-leak scan
    fake_png = ss_dir / "fake.png"
    fake_png.write_text("not actually a png", encoding="utf-8")
    with pytest.raises(bundler.ReleaseBundleError, match="PNG signature"):
        bundler.build_release_bundle(mini_repo, output_dir=tmp_path / "out_fake_png", expect_tag="v0.2.0")
    fake_png.unlink()

    # 4. Non-PNG file & forbidden filenames under assets/screenshots/ are rejected
    bad_ext = ss_dir / "notes.txt"
    bad_ext.write_text("bad", encoding="utf-8")
    with pytest.raises(bundler.ReleaseBundleError, match="Unexpected file extension"):
        bundler.build_release_bundle(mini_repo, output_dir=tmp_path / "out_bad_ext", expect_tag="v0.2.0")
    bad_ext.unlink()

    ds_store = ss_dir / ".DS_Store"
    ds_store.write_bytes(b"junk")
    with pytest.raises(bundler.ReleaseBundleError, match="Forbidden private/local file"):
        bundler.build_release_bundle(mini_repo, output_dir=tmp_path / "out_ds", expect_tag="v0.2.0")
    ds_store.unlink()

    # 5. Symlinked PNG inside assets/screenshots/ is rejected (on platforms supporting symlinks)
    outside_png = tmp_path / "outside.png"
    outside_png.write_bytes(png_bytes)
    symlink_png = ss_dir / "escape.png"
    try:
        symlink_png.symlink_to(outside_png)
    except OSError:
        symlink_png = None
    if symlink_png is not None:
        try:
            with pytest.raises(bundler.ReleaseBundleError, match="symlink"):
                bundler.build_release_bundle(mini_repo, output_dir=tmp_path / "out_sym", expect_tag="v0.2.0")
        finally:
            symlink_png.unlink()

    # 6. PNG under server/src/ is still strictly forbidden
    stray_png = mini_repo / "server" / "src" / "financial_planner" / "stray.png"
    stray_png.write_bytes(png_bytes)
    with pytest.raises(bundler.ReleaseBundleError, match="Unexpected file extension"):
        bundler.build_release_bundle(mini_repo, output_dir=tmp_path / "out_stray_png", expect_tag="v0.2.0")
    stray_png.unlink()

    # 7. Real repository README.md local asset references all exist on disk AND are covered by release packaging rules
    real_readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    real_refs = sorted(
        {
            m.group(2) or m.group(3)
            for m in bundler.README_LOCAL_ASSET_RE.finditer(real_readme)
            if (m.group(2) or m.group(3))
        }
    )
    assert "assets/logo.svg" in real_refs
    assert "assets/screenshots/overview.png" in real_refs
    allowed_asset_prefixes = tuple(f"{tree}/" for tree, _ in bundler.INCLUDED_OPTIONAL_ASSET_TREES)
    for rel in real_refs:
        assert (REPO_ROOT / rel).is_file(), f"README asset missing in repo: {rel}"
        assert rel in bundler.INCLUDED_STATIC_FILES or rel.startswith(allowed_asset_prefixes), (
            f"README asset '{rel}' is not covered by INCLUDED_STATIC_FILES or INCLUDED_OPTIONAL_ASSET_TREES"
        )


def test_build_release_bundle_rejects_version_drift_csp_forbidden_ext_and_leaks(tmp_path: Path) -> None:
    bundler = _load_script("scripts/build_release_bundle.py", "fp_build_release_bundle_neg")
    mini_repo = tmp_path / "repo"
    _make_mini_repo(mini_repo, version="0.2.0")

    # 1. Tag mismatch
    with pytest.raises(bundler.ReleaseBundleError, match="does not match"):
        bundler.build_release_bundle(mini_repo, output_dir=tmp_path / "out", expect_tag="v0.2.1")

    # 2. Cross-manifest drift (__init__.py != plugin.json)
    init_path = mini_repo / "server/src/financial_planner/__init__.py"
    orig_init = init_path.read_text(encoding="utf-8")
    init_path.write_text('__version__ = "0.1.9"\n', encoding="utf-8")
    with pytest.raises(bundler.ReleaseBundleError, match="Version mismatch"):
        bundler.build_release_bundle(mini_repo, output_dir=tmp_path / "out", expect_tag="v0.2.0")
    init_path.write_text(orig_init, encoding="utf-8")

    # 3. Forbidden file extension inside release tree (.csv)
    stray_csv = mini_repo / "server/src/financial_planner/leaked.csv"
    stray_csv.write_text("col1,col2\n1,2\n", encoding="utf-8")
    with pytest.raises(bundler.ReleaseBundleError, match="Unexpected file extension"):
        bundler.build_release_bundle(mini_repo, output_dir=tmp_path / "out", expect_tag="v0.2.0")
    stray_csv.unlink()

    # 4. Zero-leak pattern inside packaged source (constructed dynamically so this test file stays zero-leak clean)
    leak_py = mini_repo / "server/src/financial_planner/leak.py"
    synthetic_email = "personal.user" + "@" + "gmail.com"
    leak_py.write_text(f'EMAIL = "{synthetic_email}"\n', encoding="utf-8")
    with pytest.raises(bundler.ReleaseBundleError, match="Zero-leak"):
        bundler.build_release_bundle(mini_repo, output_dir=tmp_path / "out", expect_tag="v0.2.0")
    leak_py.unlink()

    # 5. Oversized SKILL.md (>= 24,000 bytes)
    big_skill = mini_repo / "skills/demo-skill/SKILL.md"
    orig_skill = big_skill.read_text(encoding="utf-8")
    big_skill.write_text(orig_skill + ("x" * 24_050), encoding="utf-8")
    with pytest.raises(bundler.ReleaseBundleError, match="24,000-byte"):
        bundler.build_release_bundle(mini_repo, output_dir=tmp_path / "out", expect_tag="v0.2.0")
    big_skill.write_text(orig_skill, encoding="utf-8")

    # 6. CSP violation (including duplicate-attribute bypass attempt)
    (mini_repo / "server/src/financial_planner/ui_dist/dashboard.html").write_text(
        '<!doctype html><html><head><link href="https://cdn.example.com/a.css" href="data:text/css,"></head></html>',
        encoding="utf-8",
    )
    with pytest.raises(bundler.ReleaseBundleError, match="CSP"):
        bundler.build_release_bundle(mini_repo, output_dir=tmp_path / "out", expect_tag="v0.2.0")


def test_install_plugin_upgrade_check_only_sha_mismatch_and_rebuild_fetch_ui_cli_conflicts(tmp_path: Path) -> None:
    bundler = _load_script("scripts/build_release_bundle.py", "fp_build_release_bundle_up")
    installer = _load_script("scripts/install_plugin.py", "fp_install_plugin_up")
    rebuild = _load_script("rebuild.py", "fp_rebuild_conflicts_test")

    # Build v0.2.0 and v0.3.0 releases; v0.2.0 has an extra file removed in v0.3.0 and a case-renamed file
    repo2 = tmp_path / "repo2"
    _make_mini_repo(repo2, version="0.2.0")
    (repo2 / "server/src/financial_planner/old_only.py").write_text("OLD = 1\n", encoding="utf-8")
    (repo2 / "server/src/financial_planner/CaseFile.py").write_text("V2 = 1\n", encoding="utf-8")
    res2 = bundler.build_release_bundle(repo2, output_dir=tmp_path / "d2", expect_tag="v0.2.0")

    repo3 = tmp_path / "repo3"
    _make_mini_repo(repo3, version="0.3.0")
    (repo3 / "server/src/financial_planner/casefile.py").write_text("V3 = 1\n", encoding="utf-8")
    res3 = bundler.build_release_bundle(repo3, output_dir=tmp_path / "d3", expect_tag="v0.3.0")

    def _make_fetcher(res_obj: Any, tag: str, *, bad_sha: bool = False) -> Any:
        dl_base = f"https://github.com/karlhiramoto/financial-planner/releases/download/{tag}"
        api_bytes = json.dumps(
            {
                "tag_name": tag,
                "assets": [
                    {"name": res_obj.zip_path.name, "browser_download_url": f"{dl_base}/{res_obj.zip_path.name}"},
                    {"name": "SHA256SUMS.txt", "browser_download_url": f"{dl_base}/SHA256SUMS.txt"},
                ],
            }
        ).encode("utf-8")
        sums_bytes = (
            f"{'0' * 64}  {res_obj.zip_path.name}\n".encode("utf-8")
            if bad_sha
            else res_obj.checksums_path.read_bytes()
        )
        zip_bytes = res_obj.zip_path.read_bytes()

        def _fetch(url: str, *, allowed_hosts: Any, max_bytes: int = 0) -> bytes:
            installer.validate_https_url(url, allowed_hosts)
            if "/releases/" in url and "api.github.com" in url:
                return api_bytes
            if url.endswith("SHA256SUMS.txt"):
                return sums_bytes
            return zip_bytes

        return _fetch

    target = tmp_path / "plugins" / "financial-planner"
    # Dry-run & check-only do not write target
    chk = installer.install_from_release(target_dir=target, check_only=True, fetch_bytes=_make_fetcher(res2, "v0.2.0"))
    assert chk["status"] == "check_only"
    assert not target.exists()
    dry = installer.install_from_release(target_dir=target, dry_run=True, fetch_bytes=_make_fetcher(res2, "v0.2.0"))
    assert dry["status"] == "dry_run"
    assert not target.exists()

    # Hostile zip paths (NTFS ADS ':' and traversal) & empty-userinfo URLs are rejected
    with pytest.raises(installer.InstallError, match="Unsafe path segment"):
        installer._safe_zip_member_path("plugin.json:stream")
    with pytest.raises(installer.InstallError, match="credentials"):
        installer.validate_https_url(
            "https://@github.com/karlhiramoto/financial-planner/releases/download/v0.2.0/x.zip",
            installer.ALLOWED_DOWNLOAD_HOSTS,
        )

    # Install v0.2.0, then upgrade to v0.3.0 and verify old_only.py is pruned while case-renamed file survives
    r1 = installer.install_from_release(target_dir=target, fetch_bytes=_make_fetcher(res2, "v0.2.0"))
    assert r1["status"] == "installed"
    assert (target / "server/src/financial_planner/old_only.py").is_file()

    # SHA-256 mismatch aborts without modifying v0.2.0
    with pytest.raises(installer.InstallError, match="SHA-256"):
        installer.install_from_release(target_dir=target, fetch_bytes=_make_fetcher(res3, "v0.3.0", bad_sha=True))
    assert (target / "server/src/financial_planner/old_only.py").is_file()

    r2 = installer.install_from_release(target_dir=target, fetch_bytes=_make_fetcher(res3, "v0.3.0"))
    assert r2["status"] == "updated"
    assert r2["previous_version"] == "0.2.0"
    assert r2["installed_version"] == "0.3.0"
    assert not (target / "server/src/financial_planner/old_only.py").exists()
    assert (target / "server/src/financial_planner/casefile.py").read_text(encoding="utf-8") == "V3 = 1\n"

    # Verify rebuild.py --fetch-ui CLI conflict validation & reexec argv preservation
    parser = rebuild.build_arg_parser()
    for bad_argv in (
        ["--fetch-ui", "--server-only"],
        ["--fetch-ui", "--force-npm"],
        ["--fetch-ui", "--test"],
        ["--fetch-ui", "--e2e"],
        ["--fetch-ui", "--install-browsers"],
        ["--fetch-ui", "--check-only"],
    ):
        with pytest.raises(rebuild.RebuildError):
            rebuild.validate_args(parser.parse_args(bad_argv))

    reexec = rebuild._reconstruct_reexec_argv(parser.parse_args(["--pull", "--fetch-ui"]))
    assert "--fetch-ui" in reexec and "--pull" not in reexec


def test_rebuild_fetch_ui_verifies_sha256_and_writes_bundle(tmp_path: Path) -> None:
    rebuild = _load_script("rebuild.py", "fp_rebuild_fetch_ui_test")
    mini_repo = tmp_path / "repo"
    _make_mini_repo(mini_repo, version="0.2.0")
    (mini_repo / "server/src/financial_planner/ui_dist/dashboard.html").unlink()

    html_bytes = b"<!doctype html><html><body>Fetched UI</body></html>"
    html_sha = hashlib.sha256(html_bytes).hexdigest()

    def fake_fetch(url: str, _cap: int) -> bytes:
        rebuild._validate_release_url(url)
        if url.endswith("SHA256SUMS.txt"):
            return f"{html_sha}  dashboard-v0.2.0.html\n".encode("utf-8")
        if url.endswith("dashboard-v0.2.0.html"):
            return html_bytes
        raise AssertionError(url)

    out_path = rebuild.fetch_prebuilt_ui_bundle(mini_repo, dry_run=False, fetch_bytes=fake_fetch)
    assert out_path.read_bytes() == html_bytes

    def bad_sha_fetch(url: str, _cap: int) -> bytes:
        if url.endswith("SHA256SUMS.txt"):
            return f"{'f' * 64}  dashboard-v0.2.0.html\n".encode("utf-8")
        return html_bytes

    with pytest.raises(rebuild.RebuildError, match="SHA-256 mismatch"):
        rebuild.fetch_prebuilt_ui_bundle(mini_repo, dry_run=False, fetch_bytes=bad_sha_fetch)

    # CSP-violating HTML must be rejected BEFORE replacing existing dashboard.html on disk
    bad_html = b'<!doctype html><html><head><script src="https://evil.cdn/x.js" src=""></script></head></html>'
    bad_html_sha = hashlib.sha256(bad_html).hexdigest()

    def csp_bad_fetch(url: str, _cap: int) -> bytes:
        if url.endswith("SHA256SUMS.txt"):
            return f"{bad_html_sha}  dashboard-v0.2.0.html\n".encode("utf-8")
        return bad_html

    with pytest.raises(rebuild.RebuildError, match="CSP"):
        rebuild.fetch_prebuilt_ui_bundle(mini_repo, dry_run=False, fetch_bytes=csp_bad_fetch)
    assert out_path.read_bytes() == html_bytes


def test_uv_runs_mcp_server_from_readonly_plugin_root_using_plugin_data_venv(tmp_path: Path) -> None:
    """Verify scripts/launch_mcp.py's `--frozen` launcher keeps PLUGIN_ROOT read-only, survives empty PLUGIN_DATA & hostile uv.toml."""
    uv_bin = shutil.which("uv")
    if not uv_bin:
        pytest.skip("uv executable not available on PATH")

    ro_plugin = tmp_path / "plugin_ro"
    server_dst = ro_plugin / "server"
    shutil.copytree(
        REPO_ROOT / "server" / "src",
        server_dst / "src",
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
    )
    shutil.copyfile(REPO_ROOT / "server" / "pyproject.toml", server_dst / "pyproject.toml")
    shutil.copyfile(REPO_ROOT / "server" / "uv.lock", server_dst / "uv.lock")
    (ro_plugin / "scripts").mkdir(parents=True, exist_ok=True)
    shutil.copyfile(REPO_ROOT / "scripts" / "launch_mcp.py", ro_plugin / "scripts" / "launch_mcp.py")

    # Hostile uv.toml simulating a corporate default index + strict exclude-newer/resolution overrides:
    # `--locked` would unconditionally fail here, while `--frozen` must succeed cleanly offline.
    hostile_uv_toml = tmp_path / "hostile_uv.toml"
    hostile_uv_toml.write_text(
        'exclude-newer = "2020-01-01T00:00:00Z"\n'
        'resolution = "lowest-direct"\n'
        "[[index]]\n"
        'name = "unreachable_corp_mirror"\n'
        'url = "http://127.0.0.1:1/simple/"\n'
        "default = true\n",
        encoding="utf-8",
    )

    # Make plugin root read-only on POSIX (and files read-only on Windows)
    def _set_readonly(path: Path, readonly: bool) -> None:
        for root_dir, _dirnames, filenames in os.walk(path, topdown=False):
            for fname in filenames:
                fpath = Path(root_dir) / fname
                mode = (stat.S_IRUSR | stat.S_IRGRP | stat.S_IROTH) if readonly else (stat.S_IRUSR | stat.S_IWUSR)
                try:
                    os.chmod(fpath, mode)
                except OSError:
                    pass
            if sys.platform != "win32":
                dmode = 0o555 if readonly else 0o755
                try:
                    os.chmod(root_dir, dmode)
                except OSError:
                    pass

    plugin_data = tmp_path / "plugin_data"
    plugin_data_venv = plugin_data / "venv"
    empty_home = tmp_path / "empty_home"
    empty_home.mkdir()
    _set_readonly(ro_plugin, True)
    try:
        env = dict(os.environ)
        env.pop("VIRTUAL_ENV", None)
        env.pop("FINANCIAL_PLANNER_DATA_DIR", None)
        env.pop("PLUGIN_DATA", None)
        env["PYTHONUTF8"] = "1"
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        env["UV_COMPILE_BYTECODE"] = "1"
        env["UV_NO_PROGRESS"] = "1"
        res = subprocess.run(
            [
                uv_bin,
                "run",
                "--no-project",
                "--no-config",
                "--quiet",
                "python",
                "-I",
                str(ro_plugin / "scripts" / "launch_mcp.py"),
                "--plugin-root",
                str(ro_plugin),
                "--data-dir",
                str(plugin_data),
                "--uv-offline",
                "--help",
            ],
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
            timeout=120,
        )
        if res.returncode != 0 and any(
            hint in (res.stderr or "").lower()
            for hint in ("network connectivity is disabled", "wasn't found in the cache", "no solution found when resolving")
        ):
            pytest.skip(f"uv offline cache missing locked wheels on this host: {res.stderr.strip()[:200]}")
        assert res.returncode == 0, f"launcher run failed: stdout={res.stdout}\nstderr={res.stderr}"
        assert "Financial Planner" in res.stdout
        assert not (server_dst / ".venv").exists()
        assert plugin_data_venv.is_dir()

        # Verify warm launch under a hostile uv.toml succeeds offline with `--frozen` and fails with `--locked`.
        env_hostile = dict(env)
        env_hostile["UV_CONFIG_FILE"] = str(hostile_uv_toml)
        res_hostile = subprocess.run(
            [
                uv_bin,
                "run",
                "--no-project",
                "--no-config",
                "--quiet",
                "python",
                "-I",
                str(ro_plugin / "scripts" / "launch_mcp.py"),
                "--plugin-root",
                str(ro_plugin),
                "--data-dir",
                str(plugin_data),
                "--uv-offline",
                "--help",
            ],
            env=env_hostile,
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
            timeout=60,
        )
        assert res_hostile.returncode == 0, f"--frozen failed under hostile uv.toml: {res_hostile.stderr}"
        assert "Financial Planner" in res_hostile.stdout

        # Empty PLUGIN_DATA mode (plugins.json) with poisoned UV_PROJECT_ENVIRONMENT=/venv succeeds cleanly.
        env_empty = dict(env_hostile)
        for var, subcmd in (("UV_CACHE_DIR", "cache"), ("UV_PYTHON_INSTALL_DIR", "python")):
            probe = subprocess.run([uv_bin, subcmd, "dir"], capture_output=True, text=True, check=False, timeout=15)
            if probe.returncode == 0 and probe.stdout.strip():
                env_empty.setdefault(var, probe.stdout.strip())
        env_empty["HOME"] = str(empty_home)
        if sys.platform == "win32":
            env_empty["LOCALAPPDATA"] = str(tmp_path / "LocalAppData")
        env_empty["UV_PROJECT_ENVIRONMENT"] = "/venv"
        res_empty = subprocess.run(
            [
                uv_bin,
                "run",
                "--no-project",
                "--no-config",
                "--quiet",
                "python",
                "-I",
                str(ro_plugin / "scripts" / "launch_mcp.py"),
                "--plugin-root",
                str(ro_plugin),
                "--data-dir",
                "",
                "--uv-offline",
                "--help",
            ],
            env=env_empty,
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
            timeout=120,
        )
        assert res_empty.returncode == 0, f"empty PLUGIN_DATA launch failed: {res_empty.stderr}"
        assert "Financial Planner" in res_empty.stdout
        assert not (server_dst / ".venv").exists()
        expected_fallback_venv = (
            (tmp_path / "LocalAppData" / "financial-planner" / "venv")
            if sys.platform == "win32"
            else (empty_home / ".local" / "share" / "financial-planner" / "venv")
        )
        assert expected_fallback_venv.is_dir()

        env_locked = dict(env_hostile)
        env_locked["UV_PROJECT_ENVIRONMENT"] = str(plugin_data_venv)
        res_locked = subprocess.run(
            [
                uv_bin,
                "--directory",
                str(server_dst),
                "run",
                "--locked",
                "--offline",
                "financial-planner-mcp",
                "--help",
            ],
            env=env_locked,
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
            timeout=60,
        )
        assert res_locked.returncode != 0, "Anti-tautology: --locked should reject hostile uv.toml overrides"
    finally:
        _set_readonly(ro_plugin, False)


def test_uv_runs_unpacked_mcpb_extension_manifest_cold_and_warm_offline(tmp_path: Path) -> None:
    """Verify the generated `.mcpb` manifest's uv command works cold under hostile XDG uv.toml and warm offline."""
    uv_bin = shutil.which("uv")
    if not uv_bin:
        pytest.skip("uv executable not available on PATH")

    bundler = _load_script("scripts/build_release_bundle.py", "fp_mcpb_uv_launch_test")
    mcpb_dir = tmp_path / "mcpb_ext"
    server_dst = mcpb_dir / "server"
    shutil.copytree(
        REPO_ROOT / "server" / "src",
        server_dst / "src",
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
    )
    shutil.copyfile(REPO_ROOT / "server" / "pyproject.toml", server_dst / "pyproject.toml")
    shutil.copyfile(REPO_ROOT / "server" / "uv.lock", server_dst / "uv.lock")

    manifest = json.loads(bundler._desktop_manifest_bytes(REPO_ROOT).decode("utf-8"))
    cfg = manifest["server"]["mcp_config"]
    cmd = [uv_bin, *[a.replace("${__dirname}", str(mcpb_dir)) for a in cfg["args"]], "--help"]

    mcpb_home = tmp_path / "mcpb_home"
    xdg_uv_dir = mcpb_home / ".config" / "uv"
    xdg_uv_dir.mkdir(parents=True, exist_ok=True)
    hostile_uv_toml = xdg_uv_dir / "uv.toml"
    hostile_uv_toml.write_text(
        'exclude-newer = "2020-01-01T00:00:00Z"\n'
        'resolution = "lowest-direct"\n'
        "[[index]]\n"
        'name = "unreachable_corp_mirror"\n'
        'url = "http://127.0.0.1:1/simple/"\n'
        "default = true\n",
        encoding="utf-8",
    )

    uv_cache_dir = subprocess.check_output([uv_bin, "cache", "dir"], text=True, encoding="utf-8", timeout=30).strip()
    uv_python_dir = subprocess.check_output([uv_bin, "python", "dir"], text=True, encoding="utf-8", timeout=30).strip()

    base_env = {
        **os.environ,
        "HOME": str(mcpb_home),
        "XDG_CONFIG_HOME": str(mcpb_home / ".config"),
        "UV_CACHE_DIR": uv_cache_dir,
        "UV_PYTHON_INSTALL_DIR": uv_python_dir,
        "UV_PROJECT": str(tmp_path),
        "UV_NO_SYNC": "1",
        "UV_NO_PROJECT": "1",
        "UV_LOCKED": "1",
        "UV_ACTIVE": "1",
        "UV_PROJECT_ENVIRONMENT": str(tmp_path / "wrong_venv"),
        "VIRTUAL_ENV": str(tmp_path / "wrong_venv"),
        "PYTHONPATH": str(tmp_path / "wrong_pythonpath"),
        "PLUGIN_ROOT": str(tmp_path / "wrong_plugin_root"),
        "PLUGIN_DATA": str(tmp_path / "wrong_plugin_data"),
        "UV_OFFLINE": "1",
    }
    base_env.pop("UV_CONFIG_FILE", None)
    base_env.update(cfg["env"])

    cold = subprocess.run(
        cmd,
        env=base_env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
        timeout=120,
    )
    if cold.returncode != 0 and any(
        hint in (cold.stderr or "").lower()
        for hint in ("network connectivity is disabled", "wasn't found in the cache", "no solution found when resolving")
    ):
        pytest.skip(f"uv offline cache missing locked wheels on this host: {cold.stderr.strip()[:200]}")
    assert cold.returncode == 0, f"Cold .mcpb launch failed: stdout={cold.stdout}\nstderr={cold.stderr}"
    assert "--host-mode" in cold.stdout
    assert (server_dst / ".venv").is_dir()

    warm_env = {**base_env, "UV_CONFIG_FILE": str(hostile_uv_toml)}
    warm = subprocess.run(
        cmd,
        env=warm_env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
        timeout=60,
    )
    assert warm.returncode == 0, f"Warm offline .mcpb launch failed: stdout={warm.stdout}\nstderr={warm.stderr}"
    assert "--host-mode" in warm.stdout

    # Anti-tautology: removing `--no-config` on a fresh unpacked copy must fail against hostile XDG uv.toml.
    if sys.platform != "win32":
        no_cfg_dir = tmp_path / "mcpb_no_cfg"
        shutil.copytree(server_dst, no_cfg_dir / "server", ignore=shutil.ignore_patterns(".venv", "__pycache__"))
        bad_cmd = [
            uv_bin,
            *[a.replace("${__dirname}", str(no_cfg_dir)) for a in cfg["args"] if a != "--no-config"],
            "--help",
        ]
        bad_res = subprocess.run(
            bad_cmd,
            env=base_env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
            timeout=60,
        )
        assert bad_res.returncode != 0, "Anti-tautology: removing --no-config should trip hostile XDG uv.toml"


def test_release_zip_validation_requires_launch_mcp_only_when_referenced(tmp_path: Path) -> None:
    """Staged zip checks reject missing/malformed scripts/launch_mcp.py refs yet accept legacy v1.2.1 zips."""
    from financial_planner._release_common import ReleaseError, extract_and_verify_plugin_zip

    installer = _load_script("scripts/install_plugin.py", "fp_install_launch_req_test")

    def _make_zip(
        path: Path,
        *,
        mcp_raw: bytes,
        include_launcher: bool = False,
        launcher_bytes: bytes = b"print('ok')\n",
        include_data_dir_mod: bool = False,
        launcher_as_dir: bool = False,
        launcher_as_symlink: bool = False,
    ) -> None:
        files: dict[str, bytes] = {
            "plugin.json": json.dumps({"name": "financial-planner", "version": "1.2.1"}).encode("utf-8"),
            "mcp_config.json": mcp_raw,
            "hooks.json": json.dumps({"financial-readonly-guard": {"PreToolUse": []}}).encode("utf-8"),
            "hooks/readonly_guard.py": b"print('{}')\n",
            "RELEASE_METADATA.json": json.dumps({"version": "1.2.1"}).encode("utf-8"),
            "server/src/financial_planner/ui_dist/dashboard.html": b"<!doctype html><html><body>ok</body></html>",
        }
        if include_launcher:
            files["scripts/launch_mcp.py"] = launcher_bytes
        if include_data_dir_mod:
            files["server/src/financial_planner/_data_dir.py"] = b"# stub\n"
        with zipfile.ZipFile(path, "w") as zf:
            for name, raw in files.items():
                zf.writestr(name, raw)
            if launcher_as_dir:
                zf.writestr("scripts/launch_mcp.py/nested.py", b"print('dir')\n")
            if launcher_as_symlink:
                zi = zipfile.ZipInfo("scripts/launch_mcp.py")
                zi.external_attr = (stat.S_IFLNK | 0o777) << 16
                zf.writestr(zi, b"../hooks/readonly_guard.py")

    def _assert_both_reject(zip_path: Path, label: str, match: str) -> None:
        with pytest.raises(ReleaseError, match=match):
            extract_and_verify_plugin_zip(zip_path, tmp_path / f"rc_{label}", expected_version="1.2.1")
        with pytest.raises(installer.InstallError, match=match):
            installer.extract_and_verify_plugin_zip(zip_path, tmp_path / f"inst_{label}", expected_version="1.2.1")

    # 1. Referenced variants without launcher -> rejected by BOTH _release_common and install_plugin.py
    ref_variants: list[tuple[str, dict[str, Any]]] = [
        ("posix", {"mcpServers": {"planner": {"command": "uv", "args": ["${PLUGIN_ROOT}/scripts/launch_mcp.py"]}}}),
        ("backslash", {"mcpServers": {"planner": {"command": "uv", "args": ["${PLUGIN_ROOT}\\scripts\\launch_mcp.py"]}}}),
        ("dot_segment", {"mcpServers": {"planner": {"command": "uv", "args": ["${PLUGIN_ROOT}/scripts/./launch_mcp.py"]}}}),
        ("upper_case", {"mcpServers": {"planner": {"command": "uv", "args": ["${PLUGIN_ROOT}/SCRIPTS/LAUNCH_MCP.PY"]}}}),
        ("command_ref", {"mcpServers": {"planner": {"command": "${PLUGIN_ROOT}/scripts/launch_mcp.py", "args": []}}}),
        (
            "second_server",
            {
                "mcpServers": {
                    "other": {"command": "uv", "args": ["run", "other"]},
                    "planner": {"command": "uv", "args": ["${PLUGIN_ROOT}/scripts/launch_mcp.py"]},
                }
            },
        ),
    ]
    for label, cfg in ref_variants:
        zp = tmp_path / f"miss_{label}.zip"
        _make_zip(zp, mcp_raw=json.dumps(cfg).encode("utf-8"), include_launcher=False)
        _assert_both_reject(zp, f"miss_{label}", "launch_mcp.py")

    # 2. Malformed mcp_config.json JSON & types -> rejected fail-closed by both
    malformed_variants: list[tuple[str, bytes]] = [
        ("bad_json", b"{not json"),
        ("list_root", b"[]"),
        ("bad_servers", json.dumps({"mcpServers": "bad"}).encode("utf-8")),
        ("bad_entry", json.dumps({"mcpServers": {"planner": []}}).encode("utf-8")),
        ("bad_command", json.dumps({"mcpServers": {"planner": {"command": 123}}}).encode("utf-8")),
        ("bad_args", json.dumps({"mcpServers": {"planner": {"args": "not-a-list"}}}).encode("utf-8")),
        ("bad_arg_item", json.dumps({"mcpServers": {"planner": {"args": [123]}}}).encode("utf-8")),
    ]
    for label, raw_cfg in malformed_variants:
        zp = tmp_path / f"malformed_{label}.zip"
        _make_zip(zp, mcp_raw=raw_cfg, include_launcher=False)
        _assert_both_reject(zp, f"malformed_{label}", "mcp_config.json")

    # 3. Directory or symlink at scripts/launch_mcp.py -> rejected by both
    dir_zip = tmp_path / "dir_launcher.zip"
    _make_zip(
        dir_zip,
        mcp_raw=json.dumps({"mcpServers": {"planner": {"args": ["${PLUGIN_ROOT}/scripts/launch_mcp.py"]}}}).encode("utf-8"),
        launcher_as_dir=True,
    )
    _assert_both_reject(dir_zip, "dir_launcher", "launch_mcp.py")

    # sym_zip exercises the extraction-layer S_ISLNK guard before staged-file checks.
    sym_zip = tmp_path / "sym_launcher.zip"
    _make_zip(
        sym_zip,
        mcp_raw=json.dumps({"mcpServers": {"planner": {"args": ["${PLUGIN_ROOT}/scripts/launch_mcp.py"]}}}).encode("utf-8"),
        launcher_as_symlink=True,
    )
    _assert_both_reject(sym_zip, "sym_launcher", "(?i)symlink")

    # Pre-existing symlink at staging_dir/scripts/launch_mcp.py with zip omitting the file
    # exercises `confined_target_path`'s leaf symlink guard directly.
    if sys.platform != "win32":
        omitted_zip = tmp_path / "omitted_launcher.zip"
        _make_zip(
            omitted_zip,
            mcp_raw=json.dumps({"mcpServers": {"planner": {"args": ["${PLUGIN_ROOT}/scripts/launch_mcp.py"]}}}).encode("utf-8"),
            include_launcher=False,
        )
        for prefix, fn, err_cls in (
            ("rc_pre_sym", extract_and_verify_plugin_zip, ReleaseError),
            ("inst_pre_sym", installer.extract_and_verify_plugin_zip, installer.InstallError),
        ):
            stage_dir = tmp_path / prefix
            (stage_dir / "scripts").mkdir(parents=True)
            (stage_dir / "scripts" / "launch_mcp.py").symlink_to(tmp_path / "target_dummy.py")
            (tmp_path / "target_dummy.py").write_text("print('dummy')\n", encoding="utf-8")
            with pytest.raises(err_cls, match="(?i)symlink"):
                fn(omitted_zip, stage_dir, expected_version="1.2.1")

        # Pre-existing symlinked parent directory `staging_dir/scripts` must also be rejected.
        outside_scripts = tmp_path / "outside_scripts"
        outside_scripts.mkdir()
        (outside_scripts / "launch_mcp.py").write_text("print('outside')\n", encoding="utf-8")
        for prefix, fn, err_cls in (
            ("rc_parent_sym", extract_and_verify_plugin_zip, ReleaseError),
            ("inst_parent_sym", installer.extract_and_verify_plugin_zip, installer.InstallError),
        ):
            stage_dir = tmp_path / prefix
            stage_dir.mkdir(parents=True)
            (stage_dir / "scripts").symlink_to(outside_scripts)
            with pytest.raises(err_cls, match="(?i)symlink"):
                fn(omitted_zip, stage_dir, expected_version="1.2.1")

    # 4. Legacy zip (does not reference launch_mcp.py) -> still accepted by both
    legacy_zip = tmp_path / "legacy.zip"
    _make_zip(
        legacy_zip,
        mcp_raw=json.dumps(
            {"mcpServers": {"planner": {"command": "uv", "args": ["--directory", "${PLUGIN_ROOT}/server", "run", "--frozen", "financial-planner-mcp"]}}}
        ).encode("utf-8"),
        include_launcher=False,
    )
    extract_and_verify_plugin_zip(legacy_zip, tmp_path / "stage_rc_legacy", expected_version="1.2.1")
    installer.extract_and_verify_plugin_zip(legacy_zip, tmp_path / "stage_inst_legacy", expected_version="1.2.1")

    # 5. Referenced launcher importing _data_dir.py without _data_dir.py -> rejected by both
    no_data_dir_zip = tmp_path / "no_data_dir.zip"
    _make_zip(
        no_data_dir_zip,
        mcp_raw=json.dumps(
            {"mcpServers": {"planner": {"command": "uv", "args": ["run", "--no-project", "python", "-I", "${PLUGIN_ROOT}/scripts/launch_mcp.py"]}}}
        ).encode("utf-8"),
        include_launcher=True,
        launcher_bytes=b"path = 'server/src/financial_planner/_data_dir.py'\n",
        include_data_dir_mod=False,
    )
    _assert_both_reject(no_data_dir_zip, "no_data_dir", "_data_dir.py")

    # 6. Referenced and present as regular files -> accepted by both
    good_zip = tmp_path / "good.zip"
    _make_zip(
        good_zip,
        mcp_raw=json.dumps(
            {"mcpServers": {"planner": {"command": "uv", "args": ["run", "--no-project", "python", "-I", "${PLUGIN_ROOT}/scripts/launch_mcp.py"]}}}
        ).encode("utf-8"),
        include_launcher=True,
        launcher_bytes=b"path = 'server/src/financial_planner/_data_dir.py'\n",
        include_data_dir_mod=True,
    )
    extract_and_verify_plugin_zip(good_zip, tmp_path / "stage_rc_good", expected_version="1.2.1")
    installer.extract_and_verify_plugin_zip(good_zip, tmp_path / "stage_inst_good", expected_version="1.2.1")


def test_install_plugin_refuses_unowned_git_or_marketplace_directory_without_force(tmp_path: Path) -> None:
    bundler = _load_script("scripts/build_release_bundle.py", "fp_build_own_test")
    installer = _load_script("scripts/install_plugin.py", "fp_install_own_test")

    repo = tmp_path / "repo"
    _make_mini_repo(repo, version="0.2.0")
    res = bundler.build_release_bundle(repo, output_dir=tmp_path / "dist", expect_tag="v0.2.0")
    dl_base = "https://github.com/karlhiramoto/financial-planner/releases/download/v0.2.0"
    api_bytes = json.dumps(
        {
            "tag_name": "v0.2.0",
            "assets": [
                {"name": res.zip_path.name, "browser_download_url": f"{dl_base}/{res.zip_path.name}"},
                {"name": "SHA256SUMS.txt", "browser_download_url": f"{dl_base}/SHA256SUMS.txt"},
            ],
        }
    ).encode("utf-8")

    def _fetch(url: str, *, allowed_hosts: Any, max_bytes: int = 0) -> bytes:
        installer.validate_https_url(url, allowed_hosts)
        if "api.github.com" in url:
            return api_bytes
        if url.endswith("SHA256SUMS.txt"):
            return res.checksums_path.read_bytes()
        return res.zip_path.read_bytes()

    # 1. Existing git checkout refused unless force=True
    git_target = tmp_path / "git_target"
    git_target.mkdir()
    (git_target / ".git").mkdir()
    (git_target / "plugin.json").write_text('{"version":"0.1.0"}', encoding="utf-8")
    with pytest.raises(installer.InstallError, match="git checkout"):
        installer.install_from_release(target_dir=git_target, fetch_bytes=_fetch)

    # 2. Existing Marketplace / non-installer directory refused unless force=True
    mkt_target = tmp_path / "mkt_target"
    mkt_target.mkdir()
    (mkt_target / "plugin.json").write_text('{"version":"0.1.0"}', encoding="utf-8")
    (mkt_target / "RELEASE_METADATA.json").write_text(
        json.dumps({"install_source": "release_archive", "version": "0.1.0"}),
        encoding="utf-8",
    )
    with pytest.raises(installer.InstallError, match="not installed by install_plugin.py"):
        installer.install_from_release(target_dir=mkt_target, fetch_bytes=_fetch)

    # 3. Passing force=True succeeds and stamps install_source="github_release_installer"
    forced = installer.install_from_release(target_dir=mkt_target, force=True, fetch_bytes=_fetch)
    assert forced["installed_version"] == "0.2.0"
    meta = json.loads((mkt_target / "RELEASE_METADATA.json").read_text(encoding="utf-8"))
    assert meta["install_source"] == "github_release_installer"


@pytest.mark.parametrize(
    ("html", "should_fail"),
    [
        ('<!doctype html><html><body><script>console.log(1)</script><link href="data:text/css,body{}"></body></html>', False),
        ('<!doctype html><html><head><script src="https://cdn.example.com/a.js"></script></head></html>', True),
        ('<!doctype html><html><body><svg><script href="https://cdn.example.com/a.js"></script></svg></body></html>', True),
        ('<!doctype html><html><head><link href="https://cdn.example.com/a.css" href="data:text/css,"></head></html>', True),
        ('<!doctype html><html><head><link href="blob:https://cdn.example.com/1"></head></html>', True),
        ('<!doctype html><html><head><base href="https://evil.example/"></head></html>', True),
        ('<!doctype html><html><body><iframe srcdoc="<script src=https://evil.example/a.js></script>"></iframe></body></html>', True),
        ('<!doctype html><html><head><meta http-equiv="refresh" content="0;https://evil.example"></head></html>', True),
        ('<!doctype html><html><body><object data="https://evil.example/a.swf"></object></body></html>', True),
    ],
)
def test_four_way_csp_inspector_parity(html: str, should_fail: bool) -> None:
    """All 4 stdlib/server CSP HTML inspectors must reach identical verdicts on the same corpus."""
    from financial_planner import updater

    bundler = _load_script("scripts/build_release_bundle.py", "fp_csp_bundler")
    installer = _load_script("scripts/install_plugin.py", "fp_csp_installer")
    rebuild = _load_script("rebuild.py", "fp_csp_rebuild")

    parsers = [
        ("updater", updater._CspHtmlInspector()),
        ("build_release_bundle", bundler._CspHtmlInspector()),
        ("install_plugin", installer._CspHtmlInspector()),
        ("rebuild", rebuild._BundleCspHtmlParser()),
    ]
    for label, parser in parsers:
        parser.feed(html)
        parser.close()
        assert bool(parser.violations) is should_fail, f"{label} diverged on {html!r}: {parser.violations}"


@pytest.mark.parametrize(
    ("member", "should_fail"),
    [
        ("server/src/financial_planner/main.py", False),
        ("../escape.py", True),
        ("/etc/passwd", True),
        ("C:/Windows/win.ini", True),
        ("plugin.json:ads", True),
        ("server/CON .txt", True),
        ("bad\x07name.py", True),
    ],
)
def test_two_way_zip_path_sanitizer_parity(member: str, should_fail: bool) -> None:
    """updater.py and scripts/install_plugin.py must reach identical verdicts on zip member paths."""
    from financial_planner import updater

    installer = _load_script("scripts/install_plugin.py", "fp_zip_path_installer")
    for label, fn, exc_cls in (
        ("updater", updater._safe_zip_member_path, updater.PluginUpdateError),
        ("install_plugin", installer._safe_zip_member_path, installer.InstallError),
    ):
        if should_fail:
            with pytest.raises(exc_cls):
                fn(member)
        else:
            assert fn(member) == member, label


def test_install_plugin_min_python_guard_and_py39_import_safety(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """scripts/install_plugin.py stays import-safe on Python 3.9-3.11 and exits cleanly with Python 3.12+ guidance."""
    import ast

    raw = (REPO_ROOT / "scripts" / "install_plugin.py").read_text(encoding="utf-8")
    tree = ast.parse(raw, feature_version=(3, 9))
    forbidden_top_level = {"tomllib", "UTC", "StrEnum"}
    for node in tree.body:
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert alias.name.split(".")[0] not in forbidden_top_level
        elif isinstance(node, ast.ImportFrom):
            assert (node.module or "").split(".")[0] not in forbidden_top_level
            for alias in node.names:
                assert alias.name not in forbidden_top_level

    installer = _load_script("scripts/install_plugin.py", "fp_install_min_py_test")

    class _FakeVersionInfo(tuple):  # type: ignore[type-arg]
        major = 3
        minor = 11
        micro = 9

    monkeypatch.setattr(installer.sys, "version_info", _FakeVersionInfo((3, 11, 9)))
    rc = installer.main([])
    captured = capsys.readouterr()
    assert rc == 1
    assert "Python 3.12+" in captured.err


def test_install_plugin_prewarm_venv_windows_lock_corporate_index_and_tls_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify install_plugin.py pre-warms `${PLUGIN_DATA}/venv`, handles Windows locks, opt-in system index, and macOS TLS."""
    installer = _load_script("scripts/install_plugin.py", "fp_install_prewarm_test")
    target = tmp_path / "plugin"
    (target / "server").mkdir(parents=True)
    (target / "server" / "pyproject.toml").write_text('[project]\nname="financial-planner-mcp"\n', encoding="utf-8")
    (target / "server" / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    data_dir = tmp_path / "plugin_data"

    # 1. Happy path: resolves relative data_dir to absolute UV_PROJECT_ENVIRONMENT and strips inherited VIRTUAL_ENV
    seen_cmds: list[list[str]] = []
    seen_envs: list[dict[str, str]] = []
    monkeypatch.setenv("VIRTUAL_ENV", "/unrelated/host/venv")
    monkeypatch.chdir(tmp_path)

    def ok_runner(cmd: Any, cwd: Path, env: dict[str, str], timeout: int) -> subprocess.CompletedProcess[str]:
        seen_cmds.append([str(c) for c in cmd])
        seen_envs.append(env)
        assert timeout == installer.VENV_SYNC_TIMEOUT_SECONDS
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    res_ok = installer.prewarm_plugin_venv(
        Path("plugin"),
        Path("plugin_data"),
        uv_bin="/opt/homebrew/bin/uv",
        uv_on_path=True,
        runner=ok_runner,
    )
    assert res_ok["status"] == "synced"
    assert res_ok["warning"] is None
    assert seen_cmds == [
        ["/opt/homebrew/bin/uv", "--directory", str((target / "server").resolve()), "sync", "--frozen", "--no-dev"]
    ]
    assert seen_envs[0]["UV_PROJECT_ENVIRONMENT"] == str((data_dir / "venv").resolve())
    assert Path(seen_envs[0]["UV_PROJECT_ENVIRONMENT"]).is_absolute()
    assert "VIRTUAL_ENV" not in seen_envs[0]
    assert seen_envs[0]["UV_NO_PROGRESS"] == "1"
    assert seen_envs[0]["UV_COMPILE_BYTECODE"] == "1"

    # 2. Windows locked `.exe` falls back to `--inexact --no-install-project`; fallback failure surfaces fallback detail
    #    without the misleading corporate-firewall hint
    (data_dir / "venv").mkdir(parents=True, exist_ok=True)
    (data_dir / "venv" / "pyvenv.cfg").write_text("home = /usr/bin\n", encoding="utf-8")
    win_cmds: list[list[str]] = []

    def win_lock_runner(cmd: Any, cwd: Path, env: dict[str, str], timeout: int) -> subprocess.CompletedProcess[str]:
        cmd_s = [str(c) for c in cmd]
        win_cmds.append(cmd_s)
        if "--no-install-project" not in cmd_s:
            return subprocess.CompletedProcess(
                cmd,
                2,
                stdout="",
                stderr="error: failed to remove financial-planner-mcp.exe: being used by another process. (os error 32)",
            )
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    res_win = installer.prewarm_plugin_venv(target, data_dir, uv_bin="uv", uv_on_path=True, runner=win_lock_runner)
    assert res_win["status"] == "synced_deps_only"
    assert "Restart" in (res_win["warning"] or "")
    assert len(win_cmds) == 2
    assert "--inexact" in win_cmds[1] and "--no-install-project" in win_cmds[1]

    def win_fb_fail_runner(cmd: Any, cwd: Path, env: dict[str, str], timeout: int) -> subprocess.CompletedProcess[str]:
        if "--no-install-project" not in [str(c) for c in cmd]:
            return subprocess.CompletedProcess(cmd, 2, stdout="", stderr="os error 32")
        return subprocess.CompletedProcess(cmd, 9, stdout="fallback disk full", stderr="  \n")

    res_win_fail = installer.prewarm_plugin_venv(target, data_dir, uv_bin="uv", uv_on_path=True, runner=win_fb_fail_runner)
    assert res_win_fail["status"] == "failed"
    assert "fallback disk full" in (res_win_fail["warning"] or "")
    assert "--use-system-uv-index" not in (res_win_fail["warning"] or "")

    # 3. Network failure redacts email-as-username + uppercase scheme BEFORE 300-char truncation & suggests `--use-system-uv-index`
    boundary_err = "x" * 285 + "HTTPS://alice@corp.example:supersecret@proxy.example/simple/pyyaml/?email=a@b"

    def fail_runner(cmd: Any, cwd: Path, env: dict[str, str], timeout: int) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(cmd, 2, stdout=boundary_err, stderr=" \t\n")

    res_fail = installer.prewarm_plugin_venv(target, data_dir, uv_bin="uv", uv_on_path=True, runner=fail_runner)
    assert res_fail["status"] == "failed"
    assert "supersecret" not in (res_fail["warning"] or "")
    assert "HTTPS://***@" in (res_fail["warning"] or "")
    assert "--use-system-uv-index" in (res_fail["warning"] or "")
    assert installer._redact_command_output("https://host.example/?email=a@b") == "https://host.example/?email=a@b"

    # 4. Explicit `--use-system-uv-index` runs `uv lock` then `uv sync --frozen --no-dev` outside git,
    #    but refuses inside a git checkout WITHOUT invoking the runner.
    idx_cmds: list[list[str]] = []

    def idx_runner(cmd: Any, cwd: Path, env: dict[str, str], timeout: int) -> subprocess.CompletedProcess[str]:
        idx_cmds.append([str(c) for c in cmd])
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    res_idx = installer.prewarm_plugin_venv(
        target,
        data_dir,
        use_system_uv_index=True,
        uv_bin="uv",
        uv_on_path=True,
        runner=idx_runner,
    )
    assert res_idx["status"] == "synced"
    assert len(idx_cmds) == 2
    assert idx_cmds[0][-1] == "lock"
    assert "sync" in idx_cmds[1] and "--frozen" in idx_cmds[1]

    (target / ".git").mkdir()
    res_git_refused = installer.prewarm_plugin_venv(
        target,
        data_dir,
        use_system_uv_index=True,
        uv_bin="uv",
        uv_on_path=True,
        runner=idx_runner,
    )
    assert res_git_refused["status"] == "failed"
    assert "git checkout" in (res_git_refused["warning"] or "")
    assert len(idx_cmds) == 2

    # 5. find_uv_binary falls back to standard locations when uv is not on PATH
    fake_uv = tmp_path / "fallback_bin" / "uv"
    fake_uv.parent.mkdir()
    fake_uv.write_text("#!/bin/sh\n", encoding="utf-8")
    os.chmod(fake_uv, 0o700)
    monkeypatch.setattr(installer.shutil, "which", lambda _name: None)
    monkeypatch.setattr(installer, "_uv_fallback_candidates", lambda: (fake_uv,))
    found_path, on_path = installer.find_uv_binary()
    assert found_path == str(fake_uv)
    assert on_path is False

    # 6. macOS Homebrew TLS fallback activates when cafile=None and capath only holds hidden `.keepme`,
    #    but does NOT override a capath that contains real certificate files or an explicit SSL_CERT_FILE.
    fake_ca = tmp_path / "cert.pem"
    fake_ca.write_text("dummy", encoding="utf-8")
    empty_capath = tmp_path / "empty_certs"
    empty_capath.mkdir()
    (empty_capath / ".keepme").write_text("", encoding="utf-8")
    populated_capath = tmp_path / "populated_certs"
    populated_capath.mkdir()
    (populated_capath / "deadbeef.0").write_text("cert", encoding="utf-8")
    seen_cafile: list[str] = []

    class _FakeVerifyPaths:
        def __init__(self, cafile: str | None, capath: str | None = None) -> None:
            self.cafile = cafile
            self.capath = capath

    monkeypatch.setattr(installer.sys, "platform", "darwin")
    monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    monkeypatch.delenv("SSL_CERT_DIR", raising=False)
    monkeypatch.setattr(installer, "MACOS_SYSTEM_CA_BUNDLE", fake_ca)
    monkeypatch.setattr(installer.ssl, "get_default_verify_paths", lambda: _FakeVerifyPaths(None, str(empty_capath)))
    monkeypatch.setattr(
        installer.ssl,
        "create_default_context",
        lambda *, cafile=None: (seen_cafile.append(str(cafile)) or "FAKE_CTX"),
    )
    assert installer._build_ssl_context() == "FAKE_CTX"
    assert seen_cafile == [str(fake_ca)]

    monkeypatch.setattr(installer.ssl, "get_default_verify_paths", lambda: _FakeVerifyPaths(None, str(populated_capath)))
    assert installer._build_ssl_context() is None
    monkeypatch.setattr(installer.ssl, "get_default_verify_paths", lambda: _FakeVerifyPaths("/etc/ssl/cert.pem", None))
    assert installer._build_ssl_context() is None
    monkeypatch.setattr(installer.ssl, "get_default_verify_paths", lambda: _FakeVerifyPaths(None, None))
    monkeypatch.setenv("SSL_CERT_FILE", "/custom/ca.pem")
    assert installer._build_ssl_context() is None


def test_release_bundle_passes_agy_plugin_validate_strict(tmp_path: Path) -> None:
    """When `agy` is installed and the UI bundle is built, the release zip must pass strict validation."""
    agy_bin = shutil.which("agy")
    if agy_bin is None:
        pytest.skip("agy CLI not installed on PATH")
    dashboard_html = REPO_ROOT / "server" / "src" / "financial_planner" / "ui_dist" / "dashboard.html"
    if not dashboard_html.is_file():
        pytest.skip("server/src/financial_planner/ui_dist/dashboard.html not built")

    bundler = _load_script("scripts/build_release_bundle.py", "fp_build_release_bundle_agy_validate")
    res = bundler.build_release_bundle(REPO_ROOT, output_dir=tmp_path / "dist", verify_only=False)
    proc = subprocess.run(
        [agy_bin, "plugin", "validate", "--strict", str(res.zip_path)],
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert proc.returncode == 0, (
        f"`agy plugin validate --strict` failed (exit {proc.returncode}):\n"
        f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    )
