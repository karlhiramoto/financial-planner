"""Cross-platform unit & workflow tests for the root `rebuild.py` script."""

from __future__ import annotations

import ast
import importlib.util
import json
import os
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
REBUILD_SCRIPT = REPO_ROOT / "rebuild.py"


def _load_rebuild_module() -> Any:
    spec = importlib.util.spec_from_file_location("fp_rebuild_under_test", REBUILD_SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


rebuild = _load_rebuild_module()


def _make_fake_repo(base: Path, *, repo_name: str = "financial-planner") -> Path:
    repo = base / repo_name
    (repo / "server" / "src" / "financial_planner").mkdir(parents=True)
    (repo / "ui").mkdir(parents=True)
    (repo / "hooks").mkdir(parents=True)
    (repo / "plugin.json").write_text(json.dumps({"name": "financial-planner"}) + "\n", encoding="utf-8")
    (repo / "server" / "pyproject.toml").write_text(
        '[project]\nname = "financial-planner-mcp"\n'
        "[project.scripts]\n"
        'financial-planner-mcp = "financial_planner.main:cli"\n'
        'financial-planner-harness = "financial_planner.harness:cli"\n',
        encoding="utf-8",
    )
    (repo / "ui" / "package.json").write_text(json.dumps({"name": "financial-planner-ui"}) + "\n", encoding="utf-8")
    (repo / "ui" / "package-lock.json").write_text(json.dumps({"lockfileVersion": 3}) + "\n", encoding="utf-8")
    (repo / "hooks" / "readonly_guard.py").write_text("# stub hook\n", encoding="utf-8")
    (repo / "hooks" / "session_rules.py").write_text("# stub session rules hook\n", encoding="utf-8")
    (repo / "rebuild.py").write_text("# v1\n", encoding="utf-8")
    return repo


def _create_link_or_junction(link_path: Path, target_dir: Path) -> None:
    try:
        os.symlink(target_dir, link_path, target_is_directory=True)
        return
    except OSError:
        if os.name == "nt":
            res = subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(link_path), str(target_dir)],
                capture_output=True,
                text=True,
                check=False,
            )
            if res.returncode == 0:
                return
    pytest.skip("Neither symlinks nor NTFS junctions could be created in this environment")


def _fake_which_factory(available: dict[str, str | None]):
    def _which(name: str) -> str | None:
        return available.get(name)

    return _which


def _version_runner(versions: dict[str, str], *, recorded: list[list[str]] | None = None):
    def _runner(
        cmd: Sequence[str],
        cwd: Path,
        env: dict[str, str] | None,
        capture: bool,
        tee: bool,
        stdin_text: str | None,
    ) -> Any:
        cmd_list = [str(c) for c in cmd]
        if recorded is not None:
            recorded.append(cmd_list)
        exe = cmd_list[0].lower()
        for key, out in versions.items():
            if key in exe:
                return rebuild.CommandResult(returncode=0, stdout=out + "\n")
        return rebuild.CommandResult(returncode=1, stderr="not found")

    return _runner


def test_rebuild_script_packaging_lf_shebang_gitattributes_and_py39_import_safety() -> None:
    raw = REBUILD_SCRIPT.read_bytes()
    assert raw.startswith(b"#!/usr/bin/env python3\n"), "rebuild.py must start with Unix LF python3 shebang"
    assert b"\r\n" not in raw, "rebuild.py must use LF line endings for macOS/Linux ./rebuild.py"

    gitattributes = (REPO_ROOT / ".gitattributes").read_text(encoding="utf-8")
    assert "rebuild.py text eol=lf" in gitattributes

    # Verify Python 3.9 syntax & zero top-level 3.11+ imports or runtime PEP 604 `X | Y` expressions
    # outside `if TYPE_CHECKING:` across rebuild.py and every leaf module it imports at top level so
    # older Python reaches main()'s friendly Python 3.12+ message.
    checked_files = (
        REBUILD_SCRIPT,
        REPO_ROOT / "server" / "src" / "financial_planner" / "_release_common.py",
        REPO_ROOT / "server" / "src" / "financial_planner" / "util" / "atomic.py",
    )
    forbidden_top_level = {"tomllib", "UTC", "StrEnum"}
    for py_file in checked_files:
        src = py_file.read_text(encoding="utf-8")
        tree = ast.parse(src, feature_version=(3, 9))
        for node in tree.body:
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert alias.name.split(".")[0] not in forbidden_top_level, f"{py_file.name}: {alias.name}"
            elif isinstance(node, ast.ImportFrom):
                assert (node.module or "").split(".")[0] not in forbidden_top_level, f"{py_file.name}: {node.module}"
                for alias in node.names:
                    assert alias.name not in forbidden_top_level, f"{py_file.name}: {alias.name}"
            if isinstance(node, ast.If) and isinstance(node.test, ast.Name) and node.test.id == "TYPE_CHECKING":
                continue
            if isinstance(node, ast.Assign):
                for sub in ast.walk(node.value):
                    assert not isinstance(sub, ast.BitOr), (
                        f"Module-level runtime `|` found at {py_file.name}:{getattr(sub, 'lineno', '?')} "
                        "(breaks Python 3.9 import before MIN_PYTHON check)"
                    )


def test_detect_platform_normalizes_windows_macos_linux() -> None:
    assert rebuild.detect_platform("Windows") == "windows"
    assert rebuild.detect_platform("Darwin") == "macos"
    assert rebuild.detect_platform("Linux") == "linux"
    assert rebuild.detect_platform("FreeBSD") == "linux"


@pytest.mark.parametrize(
    ("plat", "expected_uv_hint"),
    [
        ("windows", "astral.sh/uv/install.ps1"),
        ("macos", "brew install uv"),
        ("linux", "astral.sh/uv/install.sh"),
    ],
)
def test_check_toolchains_reports_os_specific_missing_prereqs_and_python_path_warning(
    tmp_path: Path, plat: str, expected_uv_hint: str
) -> None:
    repo = _make_fake_repo(tmp_path)
    _, errors, warnings = rebuild.check_toolchains(
        repo,
        need_server=True,
        need_ui=True,
        need_git=True,
        need_npx=True,
        platform_name=plat,
        which=_fake_which_factory({}),
        runner=_version_runner({}),
        python_version=(3, 11, 9),
    )
    joined = "\n".join(errors)
    assert "Python 3.12+" in joined
    assert expected_uv_hint in joined
    assert "Node.js 24.15+" in joined
    assert "`npm`" in joined
    assert "`npx`" in joined
    assert "`git`" in joined
    assert any("hooks.json" in w for w in warnings)


def test_check_toolchains_probes_only_needed_tools_catches_git_stub_and_old_python_on_path(tmp_path: Path) -> None:
    repo = _make_fake_repo(tmp_path)
    bins = {
        "uv": "/usr/bin/uv",
        "node": "/usr/bin/node",
        "npm": "/usr/bin/npm",
        "npx": "/usr/bin/npx",
        "git": "/usr/bin/git",
        "python": "/usr/bin/python",
    }

    # 1. Server-only must NOT probe node/npm/git/npx; old Python 2.7 on PATH emits warning
    probed: list[list[str]] = []
    info_srv, errors_srv, warnings_srv = rebuild.check_toolchains(
        repo,
        need_server=True,
        need_ui=False,
        need_git=False,
        need_npx=False,
        platform_name="macos",
        which=_fake_which_factory(bins),
        runner=_version_runner({"uv": "uv 0.13.7", "python": "Python 2.7.18"}, recorded=probed),
        python_version=(3, 12, 0),
    )
    assert errors_srv == []
    assert info_srv.node_path is None
    assert not any("node" in c[0] or "npm" in c[0] or "git" in c[0] for c in probed)
    assert any("Python 2.7.18" in w and "hooks.json" in w for w in warnings_srv)

    # 2. Broken macOS xcrun `git` shim (present via which, fails `--version`) fails with install hint
    _, errors_git, _ = rebuild.check_toolchains(
        repo,
        need_server=False,
        need_ui=False,
        need_git=True,
        need_npx=True,
        platform_name="macos",
        which=_fake_which_factory(bins),
        runner=_version_runner({}),  # both git --version and npx --version fail
        python_version=(3, 12, 0),
    )
    assert any("xcode-select --install" in e for e in errors_git)
    assert any("`npx`" in e for e in errors_git)

    # 3. Node < 24.15 (jsdom 30+ minimum) fails; Node >= 24.15 passes cleanly
    _, errors_old_node, _ = rebuild.check_toolchains(
        repo,
        need_server=True,
        need_ui=True,
        need_git=False,
        need_npx=False,
        platform_name="linux",
        which=_fake_which_factory(bins),
        runner=_version_runner({"uv": "uv 0.13.7", "node": "v24.13.1", "npm": "11.8.0", "python": "Python 3.12.5"}),
        python_version=(3, 12, 5),
    )
    assert any("Node.js 24.15+ is required, but found v24.13.1" in e for e in errors_old_node)

    info_ok, errors_ok, warnings_ok = rebuild.check_toolchains(
        repo,
        need_server=True,
        need_ui=True,
        need_git=False,
        need_npx=False,
        platform_name="macos",
        which=_fake_which_factory(bins),
        runner=_version_runner({"uv": "uv 0.13.7", "node": "v24.15.0", "npm": "11.8.0", "python": "Python 3.12.0"}),
        python_version=(3, 12, 0),
    )
    assert errors_ok == []
    assert warnings_ok == []
    assert info_ok.node_major == 24


@pytest.mark.parametrize(
    ("node_version", "supported"),
    [
        ("v22.12.0", False),
        ("v24.0.0", False),
        ("v24.13.1", False),
        ("v24.15.0", True),
        ("v25.0.0", True),
        ("v26.0.0", True),
    ],
)
def test_check_toolchains_enforces_vite_minimum_node_minor(
    tmp_path: Path, node_version: str, supported: bool
) -> None:
    """jsdom 30+ requires Node ^22.22.2 || ^24.15.0 || >=26.0.0, so a major-only check would admit 24.0-24.14."""
    _, errors, _ = rebuild.check_toolchains(
        _make_fake_repo(tmp_path),
        need_server=False,
        need_ui=True,
        need_git=False,
        need_npx=False,
        platform_name="linux",
        which=_fake_which_factory({"node": "/usr/bin/node", "npm": "/usr/bin/npm"}),
        runner=_version_runner({"node": node_version, "npm": "10.9.2"}),
        python_version=(3, 12, 0),
    )
    assert any(f"but found {node_version}" in e for e in errors) is not supported


@pytest.mark.parametrize(
    "argv",
    [
        ["--force-register"],
        ["--check-only", "--clean"],
        ["--check-only", "--pull"],
        ["--check-only", "--register"],
        ["--check-only", "--test"],
        ["--no-dev", "--test"],
        ["--no-dev", "--e2e"],
        ["--server-only", "--e2e"],
        ["--ui-only", "--e2e"],
        ["--server-only", "--install-browsers"],
    ],
)
def test_validate_args_rejects_incompatible_combinations(argv: list[str]) -> None:
    parser = rebuild.build_arg_parser()
    args = parser.parse_args(argv)
    with pytest.raises(rebuild.RebuildError) as exc_info:
        rebuild.validate_args(args)
    assert exc_info.value.exit_code == 2


def test_arg_parser_disallows_abbreviations_and_allows_ui_only_no_dev_test() -> None:
    parser = rebuild.build_arg_parser()
    with pytest.raises(SystemExit):
        parser.parse_args(["--pu"])
    args = parser.parse_args(["--ui-only", "--no-dev", "--test"])
    rebuild.validate_args(args)


def test_is_symlink_or_junction_ignores_windows_onedrive_cloud_reparse_points(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_dir = tmp_path / "onedrive_dir"
    real_dir.mkdir()
    monkeypatch.setattr(rebuild.os, "name", "nt")
    if hasattr(rebuild.os.path, "isjunction"):
        monkeypatch.setattr(rebuild.os.path, "isjunction", lambda _p: False)

    # Simulate Windows OneDrive cloud folder reparse tag (IO_REPARSE_TAG_CLOUD = 0x9000001A)
    monkeypatch.setattr(
        rebuild.os,
        "lstat",
        lambda _p: SimpleNamespace(st_file_attributes=0x0400, st_reparse_tag=0x9000001A),
    )
    assert rebuild.is_symlink_or_junction(real_dir) is False

    # Simulate real NTFS mount-point junction (0xA0000003) and symlink (0xA000000C)
    monkeypatch.setattr(
        rebuild.os,
        "lstat",
        lambda _p: SimpleNamespace(st_file_attributes=0x0400, st_reparse_tag=rebuild.IO_REPARSE_TAG_MOUNT_POINT),
    )
    assert rebuild.is_symlink_or_junction(real_dir) is True

    monkeypatch.setattr(
        rebuild.os,
        "lstat",
        lambda _p: SimpleNamespace(st_file_attributes=0x0400, st_reparse_tag=rebuild.IO_REPARSE_TAG_SYMLINK),
    )
    assert rebuild.is_symlink_or_junction(real_dir) is True


def test_clean_build_artifacts_only_removes_scoped_paths_and_respects_dry_run(tmp_path: Path) -> None:
    repo = _make_fake_repo(tmp_path)
    (repo / "server" / ".venv").mkdir()
    (repo / "ui" / "node_modules").mkdir()
    (repo / "ui" / "dist").mkdir()
    (repo / "ui" / ".vite").mkdir()
    ui_dist = repo / "server" / "src" / "financial_planner" / "ui_dist"
    ui_dist.mkdir(parents=True)
    (ui_dist / "dashboard.html").write_text("<html></html>", encoding="utf-8")

    # Simulate private user data outside repo that must NEVER be touched
    private_data = tmp_path / "private_plugin_data"
    private_data.mkdir()
    (private_data / "ledger.db").write_text("private", encoding="utf-8")

    dry_removed = rebuild.clean_build_artifacts(repo, include_server=True, include_ui=True, dry_run=True)
    assert "server/.venv" in dry_removed
    assert "ui/node_modules" in dry_removed
    assert (repo / "server" / ".venv").is_dir()
    assert (repo / "ui" / "node_modules").is_dir()

    # UI-only clean must leave server/.venv intact
    ui_removed = rebuild.clean_build_artifacts(repo, include_server=False, include_ui=True, dry_run=False)
    assert "server/.venv" not in ui_removed
    assert (repo / "server" / ".venv").is_dir()
    assert not (repo / "ui" / "node_modules").exists()
    assert not ui_dist.exists()

    # Refuses paths outside repo_root
    with pytest.raises(rebuild.RebuildError):
        rebuild._remove_path_safely(private_data, repo, dry_run=False)
    assert (private_data / "ledger.db").is_file()


def test_clean_and_install_ui_unlink_symlink_or_junction_without_deleting_target(tmp_path: Path) -> None:
    repo = _make_fake_repo(tmp_path)
    shared_target = tmp_path / "shared_node_modules"
    shared_target.mkdir()
    sentinel = shared_target / "keep-me.txt"
    sentinel.write_text("must survive", encoding="utf-8")

    link_path = repo / "ui" / "node_modules"
    _create_link_or_junction(link_path, shared_target)
    assert rebuild.is_symlink_or_junction(link_path)

    # 1. clean unlinks only the link
    removed = rebuild.clean_build_artifacts(repo, include_server=False, include_ui=True, dry_run=False)
    assert "ui/node_modules" in removed
    assert not link_path.exists()
    assert sentinel.read_text(encoding="utf-8") == "must survive"

    # 2. install_ui_dependencies also unlinks the junction before running npm ci without touching target
    _create_link_or_junction(link_path, shared_target)
    toolchain = rebuild.ToolchainInfo(
        platform_name="linux",
        python_version=(3, 12, 0),
        python_executable=sys.executable,
        uv_path="/usr/bin/uv",
        uv_version="uv 0.13.7",
        node_path="/usr/bin/node",
        node_version="v22.0.0",
        node_major=22,
        npm_path="/usr/bin/npm",
        npm_version="10.9.0",
        npx_path=None,
        npx_version=None,
        git_path=None,
        git_version=None,
        python_on_path="/usr/bin/python",
        python_on_path_version="Python 3.12.0",
    )

    def npm_stub(cmd, cwd, env, capture, tee, stdin_text):
        assert not link_path.exists(), "junction/symlink must be unlinked before npm ci"
        (link_path / ".bin").mkdir(parents=True)
        return rebuild.CommandResult(0)

    installed, _ = rebuild.install_ui_dependencies(repo, toolchain, force_npm=True, dry_run=False, runner=npm_stub)
    assert installed is True
    assert sentinel.read_text(encoding="utf-8") == "must survive"


def test_parse_pyproject_scripts_reads_tomllib_console_scripts(tmp_path: Path) -> None:
    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text(
        '[project]\nname = "demo"\n'
        "[project.scripts]\n"
        'financial-planner-mcp = "financial_planner.main:cli" # comment\n'
        'financial-planner-harness = "financial_planner.harness:cli"\n'
        "[tool.pytest.ini_options]\n"
        'testpaths = ["tests"]\n',
        encoding="utf-8",
    )
    assert rebuild.parse_pyproject_scripts(pyproject) == [
        "financial-planner-harness",
        "financial-planner-mcp",
    ]


def test_sync_python_server_windows_locked_launcher_fallback_and_strict_failures(tmp_path: Path) -> None:
    repo = _make_fake_repo(tmp_path)
    (repo / "server" / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    scripts_dir = repo / "server" / ".venv" / "Scripts"
    scripts_dir.mkdir(parents=True)
    (scripts_dir / "financial-planner-mcp.exe").write_bytes(b"exe")
    (scripts_dir / "financial-planner-harness.exe").write_bytes(b"exe")
    pkg_init = repo / "server" / "src" / "financial_planner" / "__init__.py"
    pkg_init.write_text("", encoding="utf-8")

    toolchain = rebuild.ToolchainInfo(
        platform_name="windows",
        python_version=(3, 12, 8),
        python_executable=sys.executable,
        uv_path="uv.exe",
        uv_version="uv 0.13.7",
        node_path="node.exe",
        node_version="v24.0.0",
        node_major=24,
        npm_path="npm.cmd",
        npm_version="11.0.0",
        npx_path="npx.cmd",
        npx_version="11.0.0",
        git_path="git.exe",
        git_version="git version 2.47.0",
        python_on_path="python.exe",
        python_on_path_version="Python 3.12.8",
    )

    def make_runner(*, locked_file: str, probe_path: Path, fallback_rc: int):
        calls: list[list[str]] = []

        def _run(cmd, cwd, env, capture, tee, stdin_text):
            cmd_list = [str(c) for c in cmd]
            calls.append(cmd_list)
            if "sync" in cmd_list and "--inexact" not in cmd_list:
                return rebuild.CommandResult(
                    returncode=2,
                    stdout=f"error: failed to remove file `{locked_file}`: being used by another process. (os error 32)",
                )
            if "run" in cmd_list and "--no-sync" in cmd_list:
                return rebuild.CommandResult(returncode=0, stdout=str(probe_path) + "\n")
            if "--inexact" in cmd_list and "--no-install-project" in cmd_list:
                return rebuild.CommandResult(returncode=fallback_rc)
            raise AssertionError(f"Unexpected command: {cmd_list}")

        return _run, calls

    # 1. Locked `financial-planner-harness.exe` dynamically reported and recovered via --inexact --no-install-project
    runner_ok, calls_ok = make_runner(
        locked_file=r"server\.venv\Scripts\financial-planner-harness.exe",
        probe_path=pkg_init,
        fallback_rc=0,
    )
    warnings = rebuild.sync_python_server(repo, toolchain, include_dev=True, dry_run=False, runner=runner_ok)
    assert len(warnings) == 1
    assert "financial-planner-harness.exe" in warnings[0]
    sync_calls = [c for c in calls_ok if "sync" in c]
    assert len(sync_calls) == 2
    assert all("--frozen" in c for c in sync_calls)
    assert "--inexact" in sync_calls[1] and "--no-install-project" in sync_calls[1]

    # Without server/uv.lock, sync_python_server omits `--frozen`
    (repo / "server" / "uv.lock").unlink()
    unlocked_calls: list[list[str]] = []

    def unlocked_runner(cmd, cwd, env, capture, tee, stdin_text):
        unlocked_calls.append([str(c) for c in cmd])
        return rebuild.CommandResult(returncode=0)

    rebuild.sync_python_server(repo, toolchain, include_dev=True, dry_run=False, runner=unlocked_runner)
    assert len(unlocked_calls) == 1 and "--frozen" not in unlocked_calls[0]
    (repo / "server" / "uv.lock").write_text("version = 1\n", encoding="utf-8")

    # 2. Fallback sync failure reports its distinct exit code
    runner_fb_fail, _ = make_runner(
        locked_file=r"server\.venv\Scripts\financial-planner-mcp.exe",
        probe_path=pkg_init,
        fallback_rc=7,
    )
    with pytest.raises(rebuild.RebuildError) as exc_fb:
        rebuild.sync_python_server(repo, toolchain, include_dev=True, dry_run=False, runner=runner_fb_fail)
    assert "exit code 7" in str(exc_fb.value)

    # 3. Unrelated `.pyd` lock does NOT trigger launcher fallback
    runner_pyd, calls_pyd = make_runner(
        locked_file=r"server\.venv\Lib\site-packages\numpy\_core.pyd",
        probe_path=pkg_init,
        fallback_rc=0,
    )
    with pytest.raises(rebuild.RebuildError) as exc_pyd:
        rebuild.sync_python_server(repo, toolchain, include_dev=True, dry_run=False, runner=runner_pyd)
    assert "`uv sync` failed with exit code 2" in str(exc_pyd.value)
    assert len(calls_pyd) == 1

    # 4. Editable package pointing outside repo_root/server/src/ fails loudly
    outside_pkg = tmp_path / "other_checkout" / "financial_planner" / "__init__.py"
    outside_pkg.parent.mkdir(parents=True)
    outside_pkg.write_text("", encoding="utf-8")
    runner_outside, _ = make_runner(
        locked_file=r"server\.venv\Scripts\financial-planner-mcp.exe",
        probe_path=outside_pkg,
        fallback_rc=0,
    )
    with pytest.raises(rebuild.RebuildError) as exc_outside:
        rebuild.sync_python_server(repo, toolchain, include_dev=True, dry_run=False, runner=runner_outside)
    assert "Close Antigravity" in str(exc_outside.value)

    # 5. Missing declared script launcher fails loudly
    (scripts_dir / "financial-planner-harness.exe").unlink()
    with pytest.raises(rebuild.RebuildError) as exc_missing:
        rebuild.sync_python_server(repo, toolchain, include_dev=True, dry_run=False, runner=runner_ok)
    assert "Close Antigravity" in str(exc_missing.value)


def test_install_ui_dependencies_passes_include_dev_and_tracks_lockfile_and_platform(tmp_path: Path) -> None:
    repo = _make_fake_repo(tmp_path)
    ui_dir = repo / "ui"

    def make_tc(plat: str, node_major: int) -> Any:
        return rebuild.ToolchainInfo(
            platform_name=plat,
            python_version=(3, 12, 0),
            python_executable=sys.executable,
            uv_path="/usr/bin/uv",
            uv_version="uv 0.13.7",
            node_path="/usr/bin/node",
            node_version=f"v{node_major}.0.0",
            node_major=node_major,
            npm_path="/usr/bin/npm",
            npm_version="10.9.0",
            npx_path="/usr/bin/npx",
            npx_version="10.9.0",
            git_path="/usr/bin/git",
            git_version="git version 2.47.0",
            python_on_path="/usr/bin/python",
            python_on_path_version="Python 3.12.0",
        )

    executed: list[list[str]] = []

    def npm_runner(cmd, cwd, env, capture, tee, stdin_text):
        executed.append([str(c) for c in cmd])
        bin_dir = ui_dir / "node_modules" / ".bin"
        bin_dir.mkdir(parents=True, exist_ok=True)
        (bin_dir / "tsc").write_text("#!/bin/sh\n", encoding="utf-8")
        (bin_dir / "vite").write_text("#!/bin/sh\n", encoding="utf-8")
        return rebuild.CommandResult(returncode=0)

    # 1. Fresh install runs `npm ci --include=dev`
    installed, _ = rebuild.install_ui_dependencies(
        repo, make_tc("linux", 22), force_npm=False, dry_run=False, runner=npm_runner, machine="x86_64"
    )
    assert installed is True
    assert executed == [["/usr/bin/npm", "ci", "--include=dev"]]

    # 2. Second run on same platform/Node/lockfile skips
    installed2, reason2 = rebuild.install_ui_dependencies(
        repo, make_tc("linux", 22), force_npm=False, dry_run=False, runner=npm_runner, machine="x86_64"
    )
    assert installed2 is False
    assert "unchanged" in reason2
    assert len(executed) == 1

    # 3. Switching host OS (e.g. WSL Linux <-> Windows) or Node major invalidates stamp!
    installed3, _ = rebuild.install_ui_dependencies(
        repo, make_tc("windows", 22), force_npm=False, dry_run=False, runner=npm_runner, machine="x86_64"
    )
    assert installed3 is True
    assert len(executed) == 2

    installed4, _ = rebuild.install_ui_dependencies(
        repo, make_tc("windows", 24), force_npm=False, dry_run=False, runner=npm_runner, machine="x86_64"
    )
    assert installed4 is True
    assert len(executed) == 3

    # 4. Updating package-lock.json triggers `npm ci --include=dev` again
    (ui_dir / "package-lock.json").write_text(json.dumps({"lockfileVersion": 3, "updated": True}), encoding="utf-8")
    installed5, _ = rebuild.install_ui_dependencies(
        repo, make_tc("windows", 24), force_npm=False, dry_run=False, runner=npm_runner, machine="x86_64"
    )
    assert installed5 is True
    assert len(executed) == 4

    # 5. --force-npm forces install even when unchanged
    installed6, _ = rebuild.install_ui_dependencies(
        repo, make_tc("windows", 24), force_npm=True, dry_run=False, runner=npm_runner, machine="x86_64"
    )
    assert installed6 is True
    assert len(executed) == 5


def test_verify_ui_bundle_checks_existence_empty_size_limits_relative_assets_and_js_strings(tmp_path: Path) -> None:
    repo = _make_fake_repo(tmp_path)
    bundle = repo / rebuild.UI_BUNDLE_REL

    # Missing
    missing = rebuild.verify_ui_bundle(repo)
    assert not missing.ok
    assert not missing.exists

    # 0-byte empty bundle
    bundle.parent.mkdir(parents=True, exist_ok=True)
    bundle.write_bytes(b"")
    empty = rebuild.verify_ui_bundle(repo)
    assert not empty.ok
    assert any("empty" in e.lower() for e in empty.errors)

    # Valid inline bundle containing JS string literal `<script src="https://...">` and data: icon link
    bundle.write_text(
        '<!doctype html><html><head><link rel="icon" href="data:image/svg+xml,abc"></head>'
        '<body><script>const example = \'<script src="https://cdn.example.com/a.js"></script>\';</script></body></html>',
        encoding="utf-8",
    )
    valid = rebuild.verify_ui_bundle(repo)
    assert valid.ok
    assert valid.warnings == ()
    assert valid.csp_violations == ()

    # External CDN script violates CSP
    bundle.write_text('<script src="https://cdn.example.com/app.js"></script>', encoding="utf-8")
    assert not rebuild.verify_ui_bundle(repo).ok

    # Un-inlined relative script violates single-file CSP
    bundle.write_text('<script type="module" src="/assets/index.js"></script>', encoding="utf-8")
    rel_script = rebuild.verify_ui_bundle(repo)
    assert not rel_script.ok
    assert len(rel_script.csp_violations) == 1

    # Un-inlined relative stylesheet violates single-file CSP
    bundle.write_text('<link rel="stylesheet" href="./assets/style.css">', encoding="utf-8")
    rel_link = rebuild.verify_ui_bundle(repo)
    assert not rel_link.ok
    assert len(rel_link.csp_violations) == 1

    # > 2 MiB warning (< 10 MiB still ok)
    bundle.write_bytes(b"<!doctype html>" + b"a" * (2 * 1024 * 1024 + 64))
    warn_res = rebuild.verify_ui_bundle(repo)
    assert warn_res.ok
    assert len(warn_res.warnings) == 1

    # >= 10 MiB hard error
    bundle.write_bytes(b"<!doctype html>" + b"a" * (10 * 1024 * 1024))
    too_big = rebuild.verify_ui_bundle(repo)
    assert not too_big.ok
    assert any("10 MiB" in e for e in too_big.errors)


def test_plugin_registration_check_merge_bom_collisions_wildcard_and_guards(tmp_path: Path) -> None:
    repo = _make_fake_repo(tmp_path / "Work")
    plugins_json = tmp_path / "config" / "plugins.json"
    auto_dir = tmp_path / "config" / "plugins"

    # 1. Missing plugins.json -> created from scratch via register_plugin
    assert (
        rebuild.check_plugin_registration(
            repo, platform_name="linux", plugins_json_path=plugins_json, auto_plugins_dir=auto_dir
        ).state
        == "not_registered"
    )
    dry_status = rebuild.register_plugin(
        repo, dry_run=True, platform_name="linux", plugins_json_path=plugins_json, auto_plugins_dir=auto_dir
    )
    assert dry_status.state == "would_register"
    assert not plugins_json.exists()

    created = rebuild.register_plugin(
        repo, dry_run=False, platform_name="linux", plugins_json_path=plugins_json, auto_plugins_dir=auto_dir
    )
    assert created.state == "registered"
    assert plugins_json.is_file()

    # 2. Windows BOM-encoded plugins.json + backslashes + uppercase path match & merge cleanly
    win_parent = str(repo.parent.resolve()).replace("/", "\\").upper() + "\\\\"
    plugins_json.write_bytes(
        b"\xef\xbb\xbf"
        + json.dumps(
            {
                "version": 1,
                "entries": [
                    {"path": win_parent, "include_only": ["other-plugin"]},
                    {"path": "/opt/team-plugins"},
                ],
            }
        ).encode("utf-8")
    )
    merged = rebuild.register_plugin(
        repo, dry_run=False, platform_name="windows", plugins_json_path=plugins_json, auto_plugins_dir=auto_dir
    )
    assert merged.state == "registered"
    saved = json.loads(plugins_json.read_text(encoding="utf-8"))
    assert saved["version"] == 1
    assert saved["entries"][0]["include_only"] == ["other-plugin", "financial-planner"]

    # 3. Duplicate collision detection (BOTH current checkout AND another checkout registered, in either order!)
    other_parent = (tmp_path / "OldLocation").resolve().as_posix()
    for entries_order in (
        [
            {"path": repo.parent.resolve().as_posix(), "include_only": ["financial-planner"]},
            {"path": other_parent, "include_only": ["keep-sibling", "financial-planner"]},
        ],
        [
            {"path": other_parent, "include_only": ["keep-sibling", "financial-planner"]},
            {"path": repo.parent.resolve().as_posix(), "include_only": ["financial-planner"]},
        ],
    ):
        plugins_json.write_text(json.dumps({"entries": entries_order}), encoding="utf-8")
        dup_status = rebuild.check_plugin_registration(
            repo, platform_name="linux", plugins_json_path=plugins_json, auto_plugins_dir=auto_dir
        )
        assert dup_status.state == "duplicate_registration"
        assert other_parent in dup_status.other_paths

        # Refused without --force-register
        with pytest.raises(rebuild.RebuildError):
            rebuild.register_plugin(
                repo, dry_run=False, force_register=False, platform_name="linux", plugins_json_path=plugins_json, auto_plugins_dir=auto_dir
            )
        # Cleaned up with --force-register while preserving `keep-sibling`
        fixed = rebuild.register_plugin(
            repo, dry_run=False, force_register=True, platform_name="linux", plugins_json_path=plugins_json, auto_plugins_dir=auto_dir
        )
        assert fixed.state == "registered"
        cleaned = json.loads(plugins_json.read_text(encoding="utf-8"))
        assert any(e["path"] == other_parent and e["include_only"] == ["keep-sibling"] for e in cleaned["entries"])

    # 4. Wildcard entry (no `include_only`) covering repo_root is recognized as registered
    plugins_json.write_text(json.dumps({"entries": [{"path": repo.parent.resolve().as_posix()}]}), encoding="utf-8")
    assert (
        rebuild.check_plugin_registration(
            repo, platform_name="linux", plugins_json_path=plugins_json, auto_plugins_dir=auto_dir
        ).state
        == "registered"
    )

    # 5. Auto-discovered checkout inside ~/.gemini/config/plugins/<name>
    auto_repo = _make_fake_repo(auto_dir)
    plugins_json.unlink()
    assert (
        rebuild.check_plugin_registration(
            auto_repo, platform_name="macos", plugins_json_path=plugins_json, auto_plugins_dir=auto_dir
        ).state
        == "auto_discovered"
    )
    # Checkout outside auto_dir detects collision with the copy inside auto_dir!
    assert (
        rebuild.check_plugin_registration(
            repo, platform_name="macos", plugins_json_path=plugins_json, auto_plugins_dir=auto_dir
        ).state
        == "registered_elsewhere"
    )

    # 6. Git worktrees are refused unless --force-register is set
    wt_repo = _make_fake_repo(tmp_path / ".worktrees", repo_name="feat-demo")
    (wt_repo / ".git").write_text("gitdir: ../../.git/worktrees/feat-demo\n", encoding="utf-8")
    with pytest.raises(rebuild.RebuildError):
        rebuild.register_plugin(
            wt_repo, dry_run=False, force_register=False, platform_name="linux", plugins_json_path=plugins_json, auto_plugins_dir=auto_dir
        )

    # 7. Corrupt JSON is never clobbered
    corrupt_json = tmp_path / "config" / "corrupt.json"
    corrupt_json.write_text("{not valid json", encoding="utf-8")
    with pytest.raises(rebuild.RebuildError):
        rebuild.register_plugin(
            repo, dry_run=False, platform_name="linux", plugins_json_path=corrupt_json, auto_plugins_dir=auto_dir
        )
    assert corrupt_json.read_text(encoding="utf-8") == "{not valid json"


def test_normalize_path_handles_drive_roots_and_tilde(monkeypatch: pytest.MonkeyPatch) -> None:
    assert rebuild._normalize_path_for_compare("C://", "windows") == "c:/"
    assert rebuild._normalize_path_for_compare("C:\\Users\\your-user\\Work\\..\\Work\\", "windows") == "c:/users/your-user/work"
    monkeypatch.setattr(rebuild.os.path, "expanduser", lambda p: p.replace("~", "/home/user", 1))
    assert rebuild._normalize_path_for_compare("~/Work/", "linux") == "/home/user/Work"


def test_run_rebuild_workflows_check_only_dry_run_e2e_scope_and_pull_guards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _make_fake_repo(tmp_path / "Work")
    plugins_json = tmp_path / "config" / "plugins.json"
    auto_dir = tmp_path / "config" / "plugins"
    bins = {
        "uv": "/usr/bin/uv",
        "node": "/usr/bin/node",
        "npm": "/usr/bin/npm",
        "npx": "/usr/bin/npx",
        "git": "/usr/bin/git",
        "python": "/usr/bin/python",
    }
    recorded: list[tuple[list[str], dict[str, str] | None]] = []
    pull_updates_script = {"value": False}
    git_toplevel = {"path": str(repo.resolve())}

    def workflow_runner(cmd, cwd, env, capture, tee, stdin_text):
        cmd_list = [str(c) for c in cmd]
        recorded.append((cmd_list, env))
        if cmd_list[-1] == "--version":
            if "uv" in cmd_list[0]:
                return rebuild.CommandResult(0, stdout="uv 0.13.7\n")
            if "node" in cmd_list[0]:
                return rebuild.CommandResult(0, stdout="v24.15.0\n")
            if "npm" in cmd_list[0]:
                return rebuild.CommandResult(0, stdout="11.0.0\n")
            if "npx" in cmd_list[0]:
                return rebuild.CommandResult(0, stdout="11.0.0\n")
            if "git" in cmd_list[0]:
                return rebuild.CommandResult(0, stdout="git version 2.47.0\n")
            if "python" in cmd_list[0]:
                return rebuild.CommandResult(0, stdout="Python 3.12.0\n")
        if "git" in cmd_list[0] and "--show-toplevel" in cmd_list:
            return rebuild.CommandResult(0, stdout=git_toplevel["path"] + "\n")
        if "git" in cmd_list[0] and "pull" in cmd_list:
            if pull_updates_script["value"]:
                (repo / "rebuild.py").write_text("# v2 updated by git pull\n", encoding="utf-8")
            return rebuild.CommandResult(0)
        if len(cmd_list) >= 2 and cmd_list[1].endswith("rebuild.py"):
            assert env is not None and env.get(rebuild.REEXEC_GUARD_ENV) == "1"
            assert "--pull" not in cmd_list
            return rebuild.CommandResult(0)
        if cmd_list == ["/usr/bin/npm", "ci", "--include=dev"]:
            bin_dir = repo / "ui" / "node_modules" / ".bin"
            bin_dir.mkdir(parents=True, exist_ok=True)
            (bin_dir / "tsc").write_text("#!/bin/sh\n", encoding="utf-8")
            (bin_dir / "vite").write_text("#!/bin/sh\n", encoding="utf-8")
            return rebuild.CommandResult(0)
        if cmd_list == ["/usr/bin/npm", "run", "build"]:
            bundle = repo / rebuild.UI_BUNDLE_REL
            bundle.parent.mkdir(parents=True, exist_ok=True)
            bundle.write_text("<!doctype html><html><body>ok</body></html>", encoding="utf-8")
            return rebuild.CommandResult(0)
        if "readonly_guard.py" in " ".join(cmd_list):
            assert stdin_text is not None
            payload = json.loads(stdin_text)
            if "--format" in cmd_list:
                if "place_order" not in payload["tool_name"]:
                    return rebuild.CommandResult(0, stdout="")
                out = {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny"}}
                return rebuild.CommandResult(0, stdout=json.dumps(out))
            decision = "deny" if "place_order" in payload["toolCall"]["name"] else "allow"
            return rebuild.CommandResult(0, stdout=json.dumps({"decision": decision}))
        if "session_rules.py" in " ".join(cmd_list):
            out = {"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": "rules"}}
            return rebuild.CommandResult(0, stdout=json.dumps(out))
        return rebuild.CommandResult(0)

    parser = rebuild.build_arg_parser()

    # 1. --check-only passes cleanly on unbuilt repo (exit 0) and performs zero writes
    check_report = rebuild.run_rebuild(
        parser.parse_args(["--check-only"]),
        repo_root=repo,
        platform_name="linux",
        which=_fake_which_factory(bins),
        runner=workflow_runner,
        plugins_json_path=plugins_json,
        auto_plugins_dir=auto_dir,
    )
    assert check_report.bundle_check is not None and not check_report.bundle_check.exists
    assert not plugins_json.exists()

    # 2. --dry-run with --clean --register writes nothing to disk
    (repo / "ui" / "dist").mkdir()
    dry_report = rebuild.run_rebuild(
        parser.parse_args(["--clean", "--register", "--dry-run"]),
        repo_root=repo,
        platform_name="linux",
        which=_fake_which_factory(bins),
        runner=workflow_runner,
        plugins_json_path=plugins_json,
        auto_plugins_dir=auto_dir,
    )
    assert (repo / "ui" / "dist").is_dir()
    assert not plugins_json.exists()
    assert dry_report.registration is not None and dry_report.registration.state == "would_register"

    # 3. Full fresh install + --test + --e2e + --register
    recorded.clear()
    report = rebuild.run_rebuild(
        parser.parse_args(["--test", "--e2e", "--register"]),
        repo_root=repo,
        raw_argv=["--test", "--e2e", "--register"],
        platform_name="macos",
        which=_fake_which_factory(bins),
        runner=workflow_runner,
        plugins_json_path=plugins_json,
        auto_plugins_dir=auto_dir,
    )
    assert "Python server sync (with dev extras)" in report.steps_completed
    assert "UI npm install" in report.steps_completed
    assert "UI single-file build" in report.steps_completed
    assert "Server & hook smoke check" in report.steps_completed
    assert "Python pytest suite" in report.steps_completed
    assert "UI vitest suite" in report.steps_completed
    assert "Playwright all-tabs E2E suite" in report.steps_completed
    assert any(
        cmd == ["/usr/bin/npm", "exec", "--no", "--", "playwright", "test"]
        and env is not None
        and env.get("UV_NO_SYNC") == "1"
        for cmd, env in recorded
    )

    # 4. --server-only and --ui-only skip out-of-scope steps
    srv_report = rebuild.run_rebuild(
        parser.parse_args(["--server-only"]),
        repo_root=repo,
        platform_name="linux",
        which=_fake_which_factory(bins),
        runner=workflow_runner,
        plugins_json_path=plugins_json,
        auto_plugins_dir=auto_dir,
    )
    assert "UI install & build (--server-only)" in srv_report.steps_skipped

    ui_report = rebuild.run_rebuild(
        parser.parse_args(["--ui-only"]),
        repo_root=repo,
        platform_name="linux",
        which=_fake_which_factory(bins),
        runner=workflow_runner,
        plugins_json_path=plugins_json,
        auto_plugins_dir=auto_dir,
    )
    assert "Python server sync (--ui-only)" in ui_report.steps_skipped

    # 5. --check-only fails (exit_code=1) on hard CSP defect in built dashboard.html
    (repo / rebuild.UI_BUNDLE_REL).write_text('<script src="https://evil.example/x.js"></script>', encoding="utf-8")
    with pytest.raises(rebuild.RebuildError) as exc_csp:
        rebuild.run_rebuild(
            parser.parse_args(["--check-only"]),
            repo_root=repo,
            platform_name="linux",
            which=_fake_which_factory(bins),
            runner=workflow_runner,
            plugins_json_path=plugins_json,
            auto_plugins_dir=auto_dir,
        )
    assert exc_csp.value.exit_code == 1

    # Restore valid bundle for --pull tests
    (repo / rebuild.UI_BUNDLE_REL).write_text("<!doctype html><html><body>ok</body></html>", encoding="utf-8")

    # 6. --pull refuses if git top-level is an unrelated parent repo
    git_toplevel["path"] = str(tmp_path.resolve())
    with pytest.raises(rebuild.RebuildError) as exc_top:
        rebuild.run_rebuild(
            parser.parse_args(["--pull"]),
            repo_root=repo,
            platform_name="linux",
            which=_fake_which_factory(bins),
            runner=workflow_runner,
            plugins_json_path=plugins_json,
            auto_plugins_dir=auto_dir,
        )
    assert exc_top.value.exit_code == 2
    git_toplevel["path"] = str(repo.resolve())

    # 7. --pull with unchanged rebuild.py runs inline without re-exec
    pull_updates_script["value"] = False
    monkeypatch.delenv(rebuild.REEXEC_GUARD_ENV, raising=False)
    inline_pull = rebuild.run_rebuild(
        parser.parse_args(["--pull"]),
        repo_root=repo,
        platform_name="linux",
        which=_fake_which_factory(bins),
        runner=workflow_runner,
        plugins_json_path=plugins_json,
        auto_plugins_dir=auto_dir,
    )
    assert "Delegated rebuild to updated rebuild.py" not in inline_pull.steps_completed
    assert "UI single-file build" in inline_pull.steps_completed

    # 8. --pull when rebuild.py changes triggers single re-exec (and respects REEXEC_GUARD_ENV=1)
    pull_updates_script["value"] = True
    reexec_pull = rebuild.run_rebuild(
        parser.parse_args(["--pull", "--test"]),
        repo_root=repo,
        raw_argv=["--pull", "--test"],
        platform_name="linux",
        which=_fake_which_factory(bins),
        runner=workflow_runner,
        plugins_json_path=plugins_json,
        auto_plugins_dir=auto_dir,
    )
    assert "Delegated rebuild to updated rebuild.py" in reexec_pull.steps_completed

    # With guard env set, does not loop even if rebuild.py changes again
    (repo / "rebuild.py").write_text("# v1\n", encoding="utf-8")
    monkeypatch.setenv(rebuild.REEXEC_GUARD_ENV, "1")
    guarded_pull = rebuild.run_rebuild(
        parser.parse_args(["--pull"]),
        repo_root=repo,
        platform_name="linux",
        which=_fake_which_factory(bins),
        runner=workflow_runner,
        plugins_json_path=plugins_json,
        auto_plugins_dir=auto_dir,
    )
    assert "Delegated rebuild to updated rebuild.py" not in guarded_pull.steps_completed
    assert "UI single-file build" in guarded_pull.steps_completed


def test_verify_server_smoke_exercises_real_readonly_guard_and_fails_if_hook_missing(tmp_path: Path) -> None:
    """Verify rebuild.py's PreToolUse smoke probes match hooks/readonly_guard.py and fail if missing."""
    toolchain = rebuild.ToolchainInfo(
        platform_name=rebuild.detect_platform(),
        python_version=sys.version_info[:3],
        python_executable=sys.executable,
        uv_path="uv",
        uv_version="uv 0.13.7",
        node_path=None,
        node_version=None,
        node_major=None,
        npm_path=None,
        npm_version=None,
        npx_path=None,
        npx_version=None,
        git_path=None,
        git_version=None,
        python_on_path=sys.executable,
        python_on_path_version="Python 3.12.0",
    )

    def hybrid_runner(cmd, cwd, env, capture, tee, stdin_text):
        cmd_strs = [str(c) for c in cmd]
        if "financial-planner-mcp" in cmd_strs:
            return rebuild.CommandResult(0, stdout="usage: financial-planner-mcp\n")
        return rebuild.default_command_runner(cmd, cwd, env, capture, tee, stdin_text)

    rebuild.verify_server_smoke(REPO_ROOT, toolchain, dry_run=False, runner=hybrid_runner)

    # A Claude-format guard that emits an explicit `allow` would bypass Claude Code's permission prompt.
    def allow_emitting_runner(cmd, cwd, env, capture, tee, stdin_text):
        if "--format" in [str(c) for c in cmd]:
            out = {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "allow"}}
            return rebuild.CommandResult(0, stdout=json.dumps(out))
        return hybrid_runner(cmd, cwd, env, capture, tee, stdin_text)

    with pytest.raises(rebuild.RebuildError, match="print nothing"):
        rebuild.verify_server_smoke(REPO_ROOT, toolchain, dry_run=False, runner=allow_emitting_runner)

    # A Claude-format guard that fails to deny `mcp__ibkr__place_order` (silent allow or `ask`) MUST fail loudly.
    def weak_deny_runner(cmd, cwd, env, capture, tee, stdin_text):
        if "--format" in [str(c) for c in cmd] and stdin_text and "place_order" in stdin_text:
            out = {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "ask"}}
            return rebuild.CommandResult(0, stdout=json.dumps(out))
        return hybrid_runner(cmd, cwd, env, capture, tee, stdin_text)

    with pytest.raises(rebuild.RebuildError, match="unexpected decision"):
        rebuild.verify_server_smoke(REPO_ROOT, toolchain, dry_run=False, runner=weak_deny_runner)

    # Missing hooks/readonly_guard.py MUST fail loudly
    repo_no_hook = _make_fake_repo(tmp_path / "no_guard")
    (repo_no_hook / "hooks" / "readonly_guard.py").unlink()
    with pytest.raises(rebuild.RebuildError) as exc_hook:
        rebuild.verify_server_smoke(repo_no_hook, toolchain, dry_run=False, runner=hybrid_runner)
    assert "readonly_guard.py" in str(exc_hook.value)

    # Missing hooks/session_rules.py MUST fail loudly
    repo_no_session = _make_fake_repo(tmp_path / "no_session")
    (repo_no_session / "hooks" / "session_rules.py").unlink()
    with pytest.raises(rebuild.RebuildError) as exc_session:
        rebuild.verify_server_smoke(repo_no_session, toolchain, dry_run=False, runner=hybrid_runner)
    assert "session_rules.py" in str(exc_session.value)

    # A SessionStart hook emitting empty or invalid JSON MUST fail loudly
    def bad_session_runner(cmd, cwd, env, capture, tee, stdin_text):
        if any("session_rules.py" in str(c) for c in cmd):
            return rebuild.CommandResult(0, stdout=json.dumps({"hookSpecificOutput": {"hookEventName": "SessionStart"}}))
        return hybrid_runner(cmd, cwd, env, capture, tee, stdin_text)

    with pytest.raises(rebuild.RebuildError, match="SessionStart"):
        rebuild.verify_server_smoke(REPO_ROOT, toolchain, dry_run=False, runner=bad_session_runner)


def test_build_release_ssl_context_falls_back_on_macos_when_cafile_missing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_ca = tmp_path / "cert.pem"
    fake_ca.write_text("dummy", encoding="utf-8")
    seen_cafile: list[str] = []

    class _FakeVerifyPaths:
        def __init__(self, cafile: str | None, capath: str | None = None) -> None:
            self.cafile = cafile
            self.capath = capath

    empty_capath = tmp_path / "empty_certs"
    empty_capath.mkdir()
    (empty_capath / ".keepme").write_text("", encoding="utf-8")
    populated_capath = tmp_path / "populated_certs"
    populated_capath.mkdir()
    (populated_capath / "deadbeef.0").write_text("cert", encoding="utf-8")

    monkeypatch.setattr(rebuild.sys, "platform", "darwin")
    monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    monkeypatch.delenv("SSL_CERT_DIR", raising=False)
    monkeypatch.setattr(rebuild, "MACOS_SYSTEM_CA_BUNDLE", fake_ca)
    monkeypatch.setattr(rebuild.ssl, "get_default_verify_paths", lambda: _FakeVerifyPaths(None, str(empty_capath)))
    monkeypatch.setattr(
        rebuild.ssl,
        "create_default_context",
        lambda *, cafile=None: (seen_cafile.append(str(cafile)) or "FAKE_CTX"),
    )
    assert rebuild._build_release_ssl_context() == "FAKE_CTX"
    assert seen_cafile == [str(fake_ca)]

    monkeypatch.setattr(rebuild.ssl, "get_default_verify_paths", lambda: _FakeVerifyPaths(None, str(populated_capath)))
    assert rebuild._build_release_ssl_context() is None

    monkeypatch.setattr(rebuild.sys, "platform", "linux")
    assert rebuild._build_release_ssl_context() is None
