"""Unit and end-to-end tests for the shared `_data_dir` validator and `scripts/launch_mcp.py`."""

from __future__ import annotations

import ast
import errno
import importlib.util
import json
import os
import select
import shutil
import signal
import stat
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from financial_planner import _data_dir as shared_data_dir
from financial_planner import main as fp_main
from financial_planner import runtime

REPO_ROOT = Path(__file__).resolve().parents[2]
LAUNCHER_PATH = REPO_ROOT / "scripts" / "launch_mcp.py"
SHARED_DATA_DIR_PATH = REPO_ROOT / "server" / "src" / "financial_planner" / "_data_dir.py"

_OFFLINE_CACHE_MISS_HINTS = (
    "network connectivity is disabled",
    "wasn't found in the cache",
    "no solution found when resolving",
)


def _load_launcher() -> Any:
    spec = importlib.util.spec_from_file_location("fp_launch_mcp_test", LAUNCHER_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["fp_launch_mcp_test"] = mod
    spec.loader.exec_module(mod)
    return mod


def _is_offline_cache_miss(stderr: str) -> bool:
    low = (stderr or "").lower()
    return any(hint in low for hint in _OFFLINE_CACHE_MISS_HINTS)


def _preserve_uv_dirs(env: dict[str, str], uv_bin: str) -> None:
    for var, subcmd in (("UV_CACHE_DIR", "cache"), ("UV_PYTHON_INSTALL_DIR", "python")):
        probe = subprocess.run([uv_bin, subcmd, "dir"], capture_output=True, text=True, check=False, timeout=15)
        if probe.returncode == 0 and probe.stdout.strip():
            env.setdefault(var, probe.stdout.strip())


@pytest.mark.parametrize("target_path", [LAUNCHER_PATH, SHARED_DATA_DIR_PATH], ids=["launch_mcp", "_data_dir"])
def test_launcher_and_shared_validator_are_python39_stdlib_only(target_path: Path) -> None:
    """Both modules run before the project venv exists and must stay Python 3.9+ stdlib-only."""
    src = target_path.read_text(encoding="utf-8")
    tree = ast.parse(src, filename=str(target_path), feature_version=(3, 9))
    has_future_annotations = any(
        isinstance(node, ast.ImportFrom)
        and node.module == "__future__"
        and any(alias.name == "annotations" for alias in node.names)
        for node in tree.body
    )
    assert has_future_annotations, f"{target_path.name} must declare `from __future__ import annotations` for Python 3.9+"
    allowed = set(sys.stdlib_module_names) | {"__future__"}
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0, f"Relative import forbidden in {target_path.name}"
            if node.module:
                imported.add(node.module.split(".")[0])
    assert imported, f"Expected stdlib imports in {target_path.name}"
    assert imported <= allowed, f"Non-stdlib imports in {target_path.name}: {sorted(imported - allowed)}"


def test_resolve_plugin_root_uses_valid_override_or_falls_back_to_script_parent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mod = _load_launcher()
    outside = tmp_path / "outside"
    outside.mkdir()
    monkeypatch.chdir(outside)

    fake_script = tmp_path / "repo_a" / "scripts" / "launch_mcp.py"
    fake_script.parent.mkdir(parents=True)
    fake_script.write_text("# stub\n", encoding="utf-8")
    expected_default = (tmp_path / "repo_a").resolve()

    valid_override = tmp_path / "repo_b"
    (valid_override / "server").mkdir(parents=True)
    (valid_override / "server" / "pyproject.toml").write_text("[project]\nname='x'\n", encoding="utf-8")

    invalid_override = tmp_path / "not_a_plugin"
    invalid_override.mkdir()

    assert mod.resolve_plugin_root(str(valid_override), script_path=fake_script) == valid_override.resolve()
    for bad in (
        None,
        "",
        "   ",
        "${PLUGIN_ROOT}",
        "$PLUGIN_ROOT",
        "$PLUGIN_ROOT/sub",
        "relative/path",
        "/tmp/bad\x00path",
        "/tmp/bad\npath",
        "/tmp/bad\tpath",
        "/tmp/bad\x7fpath",
        "~nonexistent_user_xyz_999",
        str(invalid_override),
    ):
        assert mod.resolve_plugin_root(bad, script_path=fake_script) == expected_default, bad


def test_shared_validator_falls_back_only_for_placeholders_and_in_repo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    monkeypatch.chdir(outside)

    plugin_root = (tmp_path / "plugin").resolve()
    plugin_root.mkdir()
    (plugin_root / "server").mkdir()
    fake_home = (tmp_path / "home").resolve()
    fake_home.mkdir()

    # Absent / placeholder inputs -> fallback with reason
    for ph in (
        None,
        "",
        "   ",
        ".",
        "./",
        ".\\",
        "${PLUGIN_DATA}",
        "$PLUGIN_DATA",
        "${PLUGIN_DATA}/sub",
        "$PLUGIN_DATA/sub",
        "$PLUGIN_DATA\\sub",
        "${PLUGIN_ROOT}",
        "$PLUGIN_ROOT",
        "$PLUGIN_ROOT/sub",
        "$PLUGIN_ROOT\\sub",
    ):
        cand, reason = shared_data_dir.classify_data_dir_candidate(ph, plugin_root=plugin_root, home=fake_home)
        assert cand is None and reason is not None, f"expected fallback for {ph!r}"

    # Explicit absolute path containing `${` mid-string is NOT treated as a placeholder fallback
    mid_dollar = tmp_path / "my${var}dir"
    cand, reason = shared_data_dir.classify_data_dir_candidate(mid_dollar, plugin_root=plugin_root, home=fake_home)
    assert cand == mid_dollar.resolve() and reason is None

    # In-repo inputs (including symlink and APFS case-variant) -> fallback with "inside plugin directory"
    in_repo_cases: list[Path] = [plugin_root, plugin_root / "server"]
    if sys.platform != "win32":
        in_repo_link = tmp_path / "link_to_plugin"
        in_repo_link.symlink_to(plugin_root / "server")
        in_repo_cases.append(in_repo_link)
    upper_root = plugin_root.parent / plugin_root.name.upper()
    if upper_root.exists() and os.path.samefile(upper_root, plugin_root):
        in_repo_cases.extend([upper_root / "server", upper_root / "new_sub"])
    for inside in in_repo_cases:
        cand, reason = shared_data_dir.classify_data_dir_candidate(inside, plugin_root=plugin_root, home=fake_home)
        assert cand is None and reason == "inside plugin directory", inside

    # Valid external paths (including sibling sharing string prefix) -> accepted
    good = tmp_path / "external_data"
    sibling = plugin_root.parent / f"{plugin_root.name}_data"
    for ok in (good, sibling):
        cand, reason = shared_data_dir.classify_data_dir_candidate(ok, plugin_root=plugin_root, home=fake_home)
        assert cand == ok.resolve() and reason is None


def test_shared_validator_and_runtime_fail_loudly_on_explicit_invalid_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    monkeypatch.chdir(outside)

    fs_root = Path(REPO_ROOT.resolve().anchor)
    invalid_cases: list[str] = [
        "data",
        "./scratch",
        "../outside",
        "-weird",
        "~",
        "~/",
        str(Path.home()),
        "C:",
        "C:relative",
        "/tmp/foo\x00bar",
        "/tmp/foo\nbar",
        "/tmp/foo\tbar",
        "/tmp/foo\x7fbar",
        "/tmp/foo\n",
        "\t/tmp/foo",
        "/tmp/foo\x0b",
        "${PLUGIN_DATA}\x00evil",
        "${PLUGIN_DATA}\n/etc/passwd",
        "$PLUGIN_DATA/\x00bad",
        "~nonexistent_user_xyz_999",
        str(fs_root),
        str(tmp_path / "does_not_exist" / ".." / "plugin"),
        str(Path.home() / "does_not_exist" / ".."),
        "/tmp/foo/../../",
    ]
    if sys.platform != "win32":
        loop_a = tmp_path / "loop_a"
        loop_b = tmp_path / "loop_b"
        loop_a.symlink_to(loop_b)
        loop_b.symlink_to(loop_a)
        invalid_cases.extend([str(loop_a), str(loop_a / "sub")])

        dangling = tmp_path / "dangling_vol"
        dangling.symlink_to(tmp_path / "unmounted_target")
        invalid_cases.extend([str(dangling), str(dangling / "sub")])
    upper_home = Path.home().parent / Path.home().name.upper()
    if upper_home.exists() and upper_home != Path.home() and os.path.samefile(upper_home, Path.home()):
        invalid_cases.append(str(upper_home))

    for bad in invalid_cases:
        with pytest.raises(ValueError):
            shared_data_dir.classify_data_dir_candidate(bad, plugin_root=REPO_ROOT)
        with pytest.raises(ValueError):
            runtime.resolve_data_dir_arg(bad)

    # Explicit invalid FINANCIAL_PLANNER_DATA_DIR fails loudly instead of falling through to PLUGIN_DATA
    valid_pd = tmp_path / "valid_pd"
    monkeypatch.setenv("FINANCIAL_PLANNER_DATA_DIR", "relative_dd")
    monkeypatch.setenv("PLUGIN_DATA", str(valid_pd))
    with pytest.raises(ValueError, match="FINANCIAL_PLANNER_DATA_DIR"):
        runtime.default_data_dir()

    # main.cli() exits 2 with clear stderr message on invalid explicit --data-dir
    monkeypatch.delenv("FINANCIAL_PLANNER_DATA_DIR", raising=False)
    monkeypatch.delenv("PLUGIN_DATA", raising=False)
    with pytest.raises(SystemExit) as exc_info:
        fp_main.cli(["--data-dir", "./scratch"])
    assert exc_info.value.code == 2
    assert "path must be absolute" in capsys.readouterr().err

    # Unmocked launcher build_launch_spec() and main() also fail loudly (exit 1, not fallback)
    mod = _load_launcher()
    with pytest.raises(ValueError, match="path must be absolute"):
        mod.build_launch_spec(
            ["--plugin-root", str(REPO_ROOT), "--data-dir", "./scratch"],
            env={"PATH": ""},
            platform="linux",
            home=tmp_path,
        )
    assert mod.main(["--plugin-root", str(REPO_ROOT), "--data-dir", "./scratch"]) == 1
    assert "path must be absolute" in capsys.readouterr().err

    # Explicit invalid PLUGIN_DATA env fails loudly in default_data_dir()
    monkeypatch.setenv("PLUGIN_DATA", "relative_pd")
    with pytest.raises(ValueError, match="PLUGIN_DATA"):
        runtime.default_data_dir()

    # Symlinked leaf, symlinked parent dir, or missing _data_dir.py is rejected with ImportError (exit 1, NOT 127)
    if sys.platform != "win32":
        fake_root = tmp_path / "sym_plugin"
        mod_dir = fake_root / "server" / "src" / "financial_planner"
        mod_dir.mkdir(parents=True)
        evil = tmp_path / "evil.py"
        evil.write_text("raise RuntimeError('should never execute')\n", encoding="utf-8")
        (mod_dir / "_data_dir.py").symlink_to(evil)
        with pytest.raises(ImportError, match="symlink"):
            mod._load_data_dir_module(fake_root)

        parent_sym_root = tmp_path / "parent_sym_plugin"
        outside_pkg = tmp_path / "outside_pkg"
        outside_pkg.mkdir()
        (outside_pkg / "_data_dir.py").write_text("raise RuntimeError('should never execute')\n", encoding="utf-8")
        (parent_sym_root / "server" / "src").mkdir(parents=True)
        (parent_sym_root / "server" / "src" / "financial_planner").symlink_to(outside_pkg)
        with pytest.raises(ImportError, match="symlink"):
            mod._load_data_dir_module(parent_sym_root)

    missing_root = tmp_path / "missing_plugin"
    (missing_root / "server").mkdir(parents=True)
    (missing_root / "server" / "pyproject.toml").write_text("[project]\nname='x'\n", encoding="utf-8")
    with pytest.raises(ImportError, match="Missing shared data-dir validator"):
        mod._load_data_dir_module(missing_root)
    assert mod.main(["--plugin-root", str(missing_root), "--data-dir", str(tmp_path / "d")]) == 1
    assert "Missing shared data-dir validator" in capsys.readouterr().err


def test_default_data_dir_precedence_and_runtime_uses_shared_module(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    plugin_root = REPO_ROOT
    home = tmp_path / "home"
    home.mkdir()
    custom_env_dir = tmp_path / "env_data"
    plugin_data_env = tmp_path / "plugin_data_env"
    explicit_arg_dir = tmp_path / "explicit_arg"

    # Explicit valid --data-dir beats both env vars
    resolved, reason = shared_data_dir.resolve_data_dir(
        explicit_arg_dir,
        plugin_root=plugin_root,
        env={"FINANCIAL_PLANNER_DATA_DIR": str(custom_env_dir), "PLUGIN_DATA": str(plugin_data_env)},
        platform="linux",
        home=home,
    )
    assert resolved == explicit_arg_dir.resolve() and reason is None

    # FINANCIAL_PLANNER_DATA_DIR wins over PLUGIN_DATA; whitespace falls through
    assert (
        shared_data_dir.default_data_dir(
            plugin_root=plugin_root,
            env={"FINANCIAL_PLANNER_DATA_DIR": str(custom_env_dir), "PLUGIN_DATA": str(plugin_data_env)},
            platform="linux",
            home=home,
        )
        == custom_env_dir.resolve()
    )
    assert (
        shared_data_dir.default_data_dir(
            plugin_root=plugin_root,
            env={"FINANCIAL_PLANNER_DATA_DIR": "   ", "PLUGIN_DATA": str(plugin_data_env)},
            platform="linux",
            home=home,
        )
        == plugin_data_env.resolve()
    )

    # Windows LOCALAPPDATA handling (valid, blank, invalid-in-repo)
    local_app_data = str(tmp_path / "LocalAppData")
    assert (
        shared_data_dir.default_data_dir(
            plugin_root=plugin_root, env={"LOCALAPPDATA": local_app_data}, platform="win32", home=home
        )
        == (Path(local_app_data) / "financial-planner").resolve()
    )
    assert (
        shared_data_dir.default_data_dir(
            plugin_root=plugin_root, env={"LOCALAPPDATA": "   "}, platform="win32", home=home
        )
        == (home / "AppData" / "Local" / "financial-planner").resolve()
    )
    assert (
        shared_data_dir.default_data_dir(
            plugin_root=plugin_root, env={"LOCALAPPDATA": str(plugin_root)}, platform="win32", home=home
        )
        == (home / "AppData" / "Local" / "financial-planner").resolve()
    )
    assert (
        shared_data_dir.default_data_dir(
            plugin_root=plugin_root, env={"LOCALAPPDATA": local_app_data + "\n"}, platform="win32", home=home
        )
        == (home / "AppData" / "Local" / "financial-planner").resolve()
    )
    def _no_home_dd() -> Path:
        raise RuntimeError("no home")

    with monkeypatch.context() as mp:
        mp.setattr(shared_data_dir.Path, "home", staticmethod(_no_home_dd))
        assert (
            shared_data_dir.default_data_dir(
                plugin_root=plugin_root, env={"LOCALAPPDATA": local_app_data}, platform="win32"
            )
            == (Path(local_app_data) / "financial-planner").resolve()
        )

    # Symlinked default fallback pointing inside plugin_root raises ValueError
    if sys.platform != "win32":
        bad_home = tmp_path / "bad_home"
        link_parent = bad_home / ".local" / "share"
        link_parent.mkdir(parents=True)
        (link_parent / "financial-planner").symlink_to(REPO_ROOT / "server")
        with pytest.raises(ValueError, match="unsafe"):
            shared_data_dir.default_data_dir(plugin_root=REPO_ROOT, env={}, platform="darwin", home=bad_home)

    # runtime.resolve_data_dir_arg warns when falling back from an in-repo path
    monkeypatch.delenv("FINANCIAL_PLANNER_DATA_DIR", raising=False)
    monkeypatch.delenv("PLUGIN_DATA", raising=False)
    with caplog.at_level("WARNING"):
        assert runtime.resolve_data_dir_arg(REPO_ROOT / "server") == runtime.default_data_dir()
    assert "inside plugin directory" in caplog.text


def test_build_launch_spec_sanitizes_env_uses_frozen_and_handles_flags(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    mod = _load_launcher()
    home = tmp_path / "home"
    home.mkdir()
    fake_uv = tmp_path / "bin" / "uv"
    fake_uv.parent.mkdir(parents=True)
    fake_uv.write_text("#!/bin/sh\n", encoding="utf-8")
    fake_uv.chmod(0o755)
    monkeypatch.setattr(mod, "find_uv_binary", lambda *_a, **_kw: str(fake_uv))

    uv_bin, cmd, child_env, data_dir, fallback_reason = mod.build_launch_spec(
        [
            "--plugin-root",
            str(REPO_ROOT),
            "--data-dir",
            "",
            "--uv-offline",
            "--",
            "--demo",
            "--host-mode",
            "antigravity",
        ],
        env={
            "PATH": str(fake_uv.parent),
            "VIRTUAL_ENV": "/nonexistent/broken",
            "UV_PROJECT": "/tmp/hijack_proj",
            "UV_LOCKED": "1",
            "UV_ACTIVE": "1",
            "UV_NO_SYNC": "1",
            "UV_NO_PROJECT": "1",
            "PYTHONPATH": "/tmp/poison_py",
            "PYTHONHOME": "/tmp/poison_home",
            "UV_PROJECT_ENVIRONMENT": "/venv",
            "CUSTOM_VAR": "keep-me",
        },
        platform="darwin",
        home=home,
    )
    expected_data_dir = (home / ".local" / "share" / "financial-planner").resolve()
    assert uv_bin == str(fake_uv)
    assert data_dir == expected_data_dir
    assert fallback_reason == "empty or unexpanded placeholder"
    for stripped in (
        "VIRTUAL_ENV",
        "UV_PROJECT",
        "UV_LOCKED",
        "UV_ACTIVE",
        "UV_NO_SYNC",
        "UV_NO_PROJECT",
        "PYTHONPATH",
        "PYTHONHOME",
    ):
        assert stripped not in child_env
    assert child_env["UV_PROJECT_ENVIRONMENT"] == str(expected_data_dir / "venv")
    assert child_env["PYTHONUTF8"] == "1"
    assert child_env["PYTHONDONTWRITEBYTECODE"] == "1"
    assert child_env["UV_COMPILE_BYTECODE"] == "1"
    assert child_env["UV_NO_PROGRESS"] == "1"
    assert child_env["CUSTOM_VAR"] == "keep-me"
    assert cmd == [
        str(fake_uv),
        "--directory",
        str(REPO_ROOT.resolve() / "server"),
        "run",
        "--frozen",
        "--offline",
        "financial-planner-mcp",
        "--data-dir",
        str(expected_data_dir),
        "--demo",
        "--host-mode",
        "antigravity",
    ]
    assert "--locked" not in cmd

    # Default (no --uv-offline), allow_abbrev=False forwards --data / --uv untouched, setdefault preserves caller env
    _uv_bin, cmd_default, env_default, _data_dir, _reason = mod.build_launch_spec(
        ["--plugin-root", str(REPO_ROOT), "--data-dir", "", "--data", "x", "--uv", "y"],
        env={"PATH": str(fake_uv.parent), "PYTHONUTF8": "0", "UV_NO_PROGRESS": "0"},
        platform="darwin",
        home=home,
    )
    assert "--offline" not in cmd_default
    assert cmd_default[-4:] == ["--data", "x", "--uv", "y"]
    assert env_default["PYTHONUTF8"] == "0"
    assert env_default["UV_NO_PROGRESS"] == "0"

    # main.cli() also sets allow_abbrev=False so forwarded `--data` cannot override `--data-dir`
    with pytest.raises(SystemExit) as exc_info:
        fp_main.cli(["--data-dir", str(expected_data_dir), "--data", str(tmp_path / "override")])
    assert exc_info.value.code == 2
    cli_err = capsys.readouterr().err
    assert "unrecognized arguments" in cli_err and "--data" in cli_err

    # Duplicate --data-dir after `--` is rejected
    for dup_args in (["--data-dir", "/tmp/other"], ["--data-dir=/tmp/other"]):
        with pytest.raises(ValueError, match="Duplicate `--data-dir`"):
            mod.build_launch_spec(
                ["--plugin-root", str(REPO_ROOT), "--data-dir", "", "--", *dup_args],
                env={"PATH": str(fake_uv.parent)},
                platform="darwin",
                home=home,
            )


def test_find_uv_binary_prefers_uv_env_hardens_path_and_returns_127(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    mod = _load_launcher()
    empty_home = tmp_path / "empty_home"
    empty_home.mkdir()
    outside = tmp_path / "cwd_poison"
    outside.mkdir()
    monkeypatch.chdir(outside)

    poison_uv = outside / "uv"
    poison_uv.write_text("#!/bin/sh\n", encoding="utf-8")
    poison_uv.chmod(0o755)
    orig_is_file = Path.is_file
    monkeypatch.setattr(
        Path,
        "is_file",
        lambda self: False if str(self) in {"/opt/homebrew/bin/uv", "/usr/local/bin/uv"} else orig_is_file(self),
    )

    # Relative/empty PATH and relative $UV must NOT execute ./uv from CWD
    assert mod.find_uv_binary({"PATH": ".:", "UV": "./uv"}, platform="linux", home=empty_home) is None
    assert mod.find_uv_binary({}, platform="linux", home=empty_home) is None

    # Non-executable ~/.local/bin/uv (0o644) is rejected on POSIX
    fake_uv = empty_home / ".local" / "bin" / "uv"
    fake_uv.parent.mkdir(parents=True)
    fake_uv.write_text("#!/bin/sh\n", encoding="utf-8")
    if sys.platform != "win32":
        fake_uv.chmod(0o644)
        assert mod.find_uv_binary({"PATH": ""}, platform="linux", home=empty_home) is None

    # Executable ~/.local/bin/uv fallback works
    fake_uv.chmod(0o755)
    assert mod.find_uv_binary({"PATH": ""}, platform="linux", home=empty_home) == str(fake_uv)

    # Absolute PATH hit wins over fallback
    abs_bin = tmp_path / "abs_bin"
    abs_bin.mkdir()
    path_uv = abs_bin / "uv"
    path_uv.write_text("#!/bin/sh\n", encoding="utf-8")
    path_uv.chmod(0o755)
    assert mod.find_uv_binary({"PATH": str(abs_bin)}, platform="linux", home=empty_home) == str(path_uv)

    # Absolute executable $UV env var wins over PATH and fallbacks
    uv_override_dir = tmp_path / "uv_override"
    uv_override_dir.mkdir()
    uv_override = uv_override_dir / "uv"
    uv_override.write_text("#!/bin/sh\n", encoding="utf-8")
    uv_override.chmod(0o755)
    assert (
        mod.find_uv_binary({"PATH": str(abs_bin), "UV": str(uv_override)}, platform="linux", home=empty_home)
        == str(uv_override)
    )

    # Windows fallback probe locates ~/.local/bin/uv.exe
    win_uv = empty_home / ".local" / "bin" / "uv.exe"
    win_uv.write_bytes(b"")
    win_uv.chmod(0o755)
    assert mod.find_uv_binary({"PATH": ""}, platform="win32", home=empty_home) == str(win_uv)

    # Path.home() RuntimeError returns None instead of crashing
    def _no_home() -> Path:
        raise RuntimeError("no home")

    monkeypatch.setattr(mod.Path, "home", staticmethod(_no_home))
    assert mod.find_uv_binary({"PATH": ""}, platform="linux") is None

    # Missing uv returns exit code 127 with clear stderr message
    monkeypatch.setattr(mod, "find_uv_binary", lambda *_a, **_kw: None)
    assert mod.main(["--plugin-root", str(REPO_ROOT), "--data-dir", str(tmp_path / "d")]) == 127
    assert "Could not locate `uv`" in capsys.readouterr().err


def test_ensure_private_data_dir_and_main_dispatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    mod = _load_launcher()
    target = tmp_path / "private_data"
    if sys.platform != "win32":
        target.mkdir(mode=0o755)
        mod.ensure_private_data_dir(target, platform="darwin")
        assert stat.S_IMODE(target.stat().st_mode) == 0o700

        real_dir = tmp_path / "real_0755"
        real_dir.mkdir()
        os.chmod(real_dir, 0o755)  # noqa: S103
        sym = tmp_path / "sym_data"
        sym.symlink_to(real_dir)
        with pytest.raises(OSError, match="symlink") as exc_info:
            mod.ensure_private_data_dir(sym, platform="darwin")
        assert exc_info.value.errno == errno.ELOOP
        assert stat.S_IMODE(real_dir.stat().st_mode) == 0o755

        win_target = tmp_path / "win_0755"
        win_target.mkdir()
        os.chmod(win_target, 0o755)  # noqa: S103
        mod.ensure_private_data_dir(win_target, platform="win32")
        assert stat.S_IMODE(win_target.stat().st_mode) == 0o755

        # Post-mkdir O_NOFOLLOW ELOOP race must re-raise instead of silently returning
        if hasattr(os, "O_NOFOLLOW") and hasattr(os, "O_DIRECTORY") and hasattr(os, "fchmod"):
            race_target = tmp_path / "race_data"
            race_target.mkdir(mode=0o700)

            def _raise_eloop(*_a: Any, **_kw: Any) -> int:
                raise OSError(errno.ELOOP, "symlink race")

            with monkeypatch.context() as mp:
                mp.setattr(mod.os, "open", _raise_eloop)
                with pytest.raises(OSError) as eloop_exc:
                    mod.ensure_private_data_dir(race_target, platform="darwin")
                assert eloop_exc.value.errno == errno.ELOOP

        # POSIX fallback branch (without fchmod) must also refuse a symlink swap during mkdir
        fallback_real = tmp_path / "fb_real"
        fallback_real.mkdir()
        os.chmod(fallback_real, 0o755)  # noqa: S103
        fb_link = tmp_path / "fb_link"
        orig_is_symlink = Path.is_symlink
        seen_fb = {"count": 0}

        def _swap_during_mkdir(self: Path) -> bool:
            if self == fb_link:
                seen_fb["count"] += 1
                if seen_fb["count"] == 1:
                    return False
                return True
            return orig_is_symlink(self)

        with monkeypatch.context() as mp:
            mp.delattr(mod.os, "fchmod", raising=False)
            mp.setattr(Path, "is_symlink", _swap_during_mkdir)
            with pytest.raises(OSError) as fb_exc:
                mod.ensure_private_data_dir(fb_link, platform="darwin")
            assert fb_exc.value.errno == errno.ELOOP

    # Mocked main() emits stderr fallback notice and calls ensure_private_data_dir before os.execve
    events: list[tuple[str, Any]] = []
    fake_uv = str(tmp_path / "uv")
    fake_cmd = [fake_uv, "--help"]
    fake_env = {"UV_PROJECT_ENVIRONMENT": str(target / "venv")}
    monkeypatch.setattr(
        mod,
        "build_launch_spec",
        lambda _argv: (fake_uv, fake_cmd, fake_env, target, "empty or unexpanded placeholder"),
    )
    monkeypatch.setattr(mod, "ensure_private_data_dir", lambda d: events.append(("mkdir", d)))
    monkeypatch.setattr(mod.sys, "platform", "linux")
    monkeypatch.setattr(mod.os, "execve", lambda exe, cmd, env: events.append(("execve", (exe, cmd, env))))
    assert mod.main([]) == 127
    assert events == [("mkdir", target), ("execve", (os.path.abspath(fake_uv), fake_cmd, fake_env))]
    assert "fallback (empty or unexpanded placeholder)" in capsys.readouterr().err

    # Windows subprocess.run returncode and KeyboardInterrupt -> 130
    monkeypatch.setattr(mod.sys, "platform", "win32")
    monkeypatch.setattr(mod.subprocess, "run", lambda cmd, env, check: subprocess.CompletedProcess(cmd, 42))
    assert mod.main([]) == 42

    def _raise_kbd(_cmd: Any, env: Any, check: Any) -> Any:
        raise KeyboardInterrupt

    monkeypatch.setattr(mod.subprocess, "run", _raise_kbd)
    assert mod.main([]) == 130

    # ValueError / RuntimeError -> exit 1; mkdir OSError -> exit 1; execve/subprocess OSError -> exit 126
    for exc_cls, msg in ((ValueError, "unsafe data dir"), (RuntimeError, "Could not determine home directory")):
        def _raise_cfg(_argv: Any, _c: type[Exception] = exc_cls, _m: str = msg) -> Any:
            raise _c(_m)

        monkeypatch.setattr(mod, "build_launch_spec", _raise_cfg)
        assert mod.main([]) == 1
        assert msg in capsys.readouterr().err

    monkeypatch.setattr(mod, "build_launch_spec", lambda _argv: (fake_uv, fake_cmd, fake_env, target, None))

    def _raise_mkdir_oserr(_d: Any) -> None:
        raise PermissionError("read-only parent")

    monkeypatch.setattr(mod, "ensure_private_data_dir", _raise_mkdir_oserr)
    assert mod.main([]) == 1
    assert "read-only parent" in capsys.readouterr().err

    monkeypatch.setattr(mod, "ensure_private_data_dir", lambda _d: None)

    def _raise_exec_oserr(_exe: Any, _cmd: Any, _env: Any) -> None:
        raise OSError("exec failed")

    monkeypatch.setattr(mod.sys, "platform", "linux")
    monkeypatch.setattr(mod.os, "execve", _raise_exec_oserr)
    assert mod.main([]) == 126
    assert "exec failed" in capsys.readouterr().err

    def _raise_sub_oserr(_cmd: Any, env: Any, check: Any) -> Any:
        raise OSError("spawn failed")

    monkeypatch.setattr(mod.sys, "platform", "win32")
    monkeypatch.setattr(mod.subprocess, "run", _raise_sub_oserr)
    assert mod.main([]) == 126
    assert "spawn failed" in capsys.readouterr().err


def test_mcp_config_launcher_handles_empty_and_placeholder_plugin_data_end_to_end(tmp_path: Path) -> None:
    uv_bin = shutil.which("uv")
    if not uv_bin:
        pytest.skip("uv executable not available on PATH")

    mcp_cfg = json.loads((REPO_ROOT / "mcp_config.json").read_text(encoding="utf-8"))
    srv = mcp_cfg["mcpServers"]["planner"]
    assert srv["command"] == "uv"
    assert "UV_PROJECT_ENVIRONMENT" not in srv["env"]
    assert srv["env"].get("VIRTUAL_ENV") == ""

    broken_venv = tmp_path / "broken_venv"
    broken_bin = broken_venv / ("Scripts" if sys.platform == "win32" else "bin")
    broken_bin.mkdir(parents=True)
    (broken_venv / "pyvenv.cfg").write_text("home = /nonexistent/python/bin\n", encoding="utf-8")
    broken_py = broken_bin / ("python.exe" if sys.platform == "win32" else "python")
    broken_py.write_text("#!/bin/sh\nexit 99\n", encoding="utf-8")
    if sys.platform != "win32":
        broken_py.chmod(0o755)

    for idx, raw_data_dir in enumerate(("", "${PLUGIN_DATA}")):
        fake_home = tmp_path / f"fake_home_{idx}"
        fake_home.mkdir()
        fallback_data_dir = (
            (tmp_path / f"LocalAppData_{idx}" / "financial-planner")
            if sys.platform == "win32"
            else (fake_home / ".local" / "share" / "financial-planner")
        )

        env = dict(os.environ)
        _preserve_uv_dirs(env, uv_bin)
        env["HOME"] = str(fake_home)
        if sys.platform == "win32":
            env["LOCALAPPDATA"] = str(tmp_path / f"LocalAppData_{idx}")
        env["VIRTUAL_ENV"] = str(broken_venv)
        env["UV_PROJECT_ENVIRONMENT"] = "/venv"
        env.pop("FINANCIAL_PLANNER_DATA_DIR", None)
        env.pop("PLUGIN_DATA", None)
        env.update(srv["env"])
        env["UV_COMPILE_BYTECODE"] = "0"  # Speed up cold venv creation in tests

        args = [
            arg.replace("${PLUGIN_ROOT}", str(REPO_ROOT)).replace("${PLUGIN_DATA}", raw_data_dir)
            for arg in srv["args"]
        ]
        args.extend(["--uv-offline", "--help"])
        res = subprocess.run(
            [uv_bin, *args],
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
            timeout=120,
        )
        if res.returncode != 0 and _is_offline_cache_miss(res.stderr):
            pytest.skip(f"uv offline cache missing locked wheels on this host: {res.stderr.strip()[:200]}")
        assert res.returncode == 0, f"launcher failed for {raw_data_dir!r}: stdout={res.stdout}\nstderr={res.stderr}"
        assert "Financial Planner" in res.stdout
        assert (
            f"--data-dir fallback (empty or unexpanded placeholder); using '{fallback_data_dir.resolve()}'"
            in res.stderr
        )
        assert (fallback_data_dir / "venv").is_dir()
        if sys.platform != "win32":
            assert stat.S_IMODE(fallback_data_dir.stat().st_mode) == 0o700


@pytest.mark.parametrize("close_stdin_first", [False, True])
def test_mcp_config_launcher_exits_zero_on_sigterm(tmp_path: Path, close_stdin_first: bool) -> None:
    if sys.platform == "win32":
        pytest.skip("POSIX SIGTERM test")
    uv_bin = shutil.which("uv")
    if not uv_bin:
        pytest.skip("uv executable not available on PATH")

    mcp_cfg = json.loads((REPO_ROOT / "mcp_config.json").read_text(encoding="utf-8"))
    srv = mcp_cfg["mcpServers"]["planner"]
    data_dir = tmp_path / "plugin_data"
    args = [
        arg.replace("${PLUGIN_ROOT}", str(REPO_ROOT)).replace("${PLUGIN_DATA}", str(data_dir))
        for arg in srv["args"]
    ]

    env = dict(os.environ)
    _preserve_uv_dirs(env, uv_bin)
    env.pop("VIRTUAL_ENV", None)
    env["UV_PROJECT_ENVIRONMENT"] = "/venv"
    env.update(srv["env"])
    env["UV_COMPILE_BYTECODE"] = "0"

    warm = subprocess.run(
        [uv_bin, *args, "--uv-offline", "--help"],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
        timeout=120,
    )
    if warm.returncode != 0 and _is_offline_cache_miss(warm.stderr):
        pytest.skip(f"uv offline cache missing locked wheels on this host: {warm.stderr.strip()[:200]}")
    assert warm.returncode == 0, f"warmup failed: {warm.stderr}"

    proc = subprocess.Popen(
        [uv_bin, *args, "--uv-offline", "--demo"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
        start_new_session=True,
    )
    try:
        assert proc.stdin is not None and proc.stdout is not None
        init_req = json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {"name": "sigterm-test", "version": "1.0"},
                },
            }
        )
        proc.stdin.write((init_req + "\n").encode("utf-8"))
        proc.stdin.flush()
        ready, _, _ = select.select([proc.stdout], [], [], 15.0)
        assert ready, "Timed out waiting for MCP initialize response over stdio"
        line = proc.stdout.readline().decode("utf-8", errors="replace").strip()
        assert line, (
            f"MCP server exited before responding to initialize; "
            f"stderr={proc.stderr.read().decode('utf-8', errors='replace') if proc.stderr else ''}"
        )
        assert json.loads(line)["id"] == 1

        if close_stdin_first:
            proc.stdin.close()
            time.sleep(0.02)
            deadline = time.monotonic() + 10.0
            while proc.poll() is None and time.monotonic() < deadline:
                try:
                    os.killpg(proc.pid, signal.SIGTERM)
                except ProcessLookupError:
                    break
                time.sleep(0.01)
        else:
            proc.send_signal(signal.SIGTERM)
        rc = proc.wait(timeout=10)
        stderr_out = proc.stderr.read().decode("utf-8", errors="replace") if proc.stderr else ""
        assert rc == 0, f"Expected clean exit 0 on SIGTERM (close_stdin_first={close_stdin_first}), got {rc}; stderr={stderr_out}"
        assert "Traceback" not in stderr_out
        assert "error:" not in stderr_out.lower()
        assert "exit status" not in stderr_out.lower()
    finally:
        if proc.poll() is None:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            except OSError:
                proc.kill()
            proc.wait(timeout=5)
        for pipe in (proc.stdin, proc.stdout, proc.stderr):
            if pipe is not None:
                pipe.close()
