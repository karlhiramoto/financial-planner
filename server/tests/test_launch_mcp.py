"""Unit and end-to-end tests for the stdlib-only cross-platform MCP launcher (`scripts/launch_mcp.py`)."""

from __future__ import annotations

import ast
import importlib.util
import json
import os
import select
import shutil
import signal
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
LAUNCHER_PATH = REPO_ROOT / "scripts" / "launch_mcp.py"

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


def test_launcher_imports_stdlib_only() -> None:
    """`scripts/launch_mcp.py` runs under `uv run --no-project python -I` and must import stdlib only."""
    tree = ast.parse(LAUNCHER_PATH.read_text(encoding="utf-8"), filename=str(LAUNCHER_PATH))
    allowed = set(sys.stdlib_module_names) | {"__future__"}
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module.split(".")[0])
    assert imported, "Expected stdlib imports"
    assert imported <= allowed, f"Non-stdlib imports in scripts/launch_mcp.py: {sorted(imported - allowed)}"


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


def test_validate_data_dir_candidate_rejects_unsafe_paths_and_symlinks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mod = _load_launcher()
    outside = tmp_path / "outside"
    outside.mkdir()
    monkeypatch.chdir(outside)

    plugin_root = (tmp_path / "plugin").resolve()
    plugin_root.mkdir()
    fake_home = (tmp_path / "home").resolve()
    fake_home.mkdir()
    fs_root = Path(plugin_root.anchor)

    bad_candidates: list[str | None] = [
        None,
        "",
        "   ",
        ".",
        "./",
        ".\\",
        "data",
        "./data",
        "./.",
        "..",
        "-weird",
        "~",
        "~/",
        str(fake_home),
        "${PLUGIN_DATA}",
        "$PLUGIN_DATA",
        "${PLUGIN_DATA}/sub",
        "$PLUGIN_DATA/sub",
        "$PLUGIN_ROOT/sub",
        "C:",
        "C:relative",
        "/tmp/foo\x00bar",
        "/tmp/foo\nbar",
        "/tmp/foo\tbar",
        "/tmp/foo\x7fbar",
        "~nonexistent_user_xyz_999",
        str(fs_root),
        str(plugin_root),
        str(plugin_root / "server"),
        str(tmp_path / "does_not_exist" / ".." / "plugin"),
        str(tmp_path / "does_not_exist" / ".." / "plugin" / "server"),
        str(tmp_path / "does_not_exist" / ".." / ".." / ".." / ".." / ".." / ".."),
        str(fake_home / "does_not_exist" / ".."),
        "/tmp/foo/../../",
    ]
    if sys.platform != "win32":
        in_repo_link = tmp_path / "link_to_plugin"
        in_repo_link.symlink_to(plugin_root / "server")
        bad_candidates.append(str(in_repo_link))
        bad_candidates.append(str(tmp_path / "does_not_exist" / ".." / "link_to_plugin"))

        loop_a = tmp_path / "loop_a"
        loop_b = tmp_path / "loop_b"
        loop_a.symlink_to(loop_b)
        loop_b.symlink_to(loop_a)
        bad_candidates.append(str(loop_a))
        bad_candidates.append(str(loop_a / "sub"))

        dangling = tmp_path / "dangling_link"
        dangling.symlink_to(tmp_path / "nonexistent_target")
        bad_candidates.append(str(dangling / "child"))

    for bad in bad_candidates:
        assert mod.validate_data_dir_candidate(bad, plugin_root=plugin_root, home=fake_home) is None, (
            f"should reject {bad!r}"
        )

    good = tmp_path / "external_data"
    assert mod.validate_data_dir_candidate(str(good), plugin_root=plugin_root, home=fake_home) == good.resolve()

    # Sibling directory sharing a string prefix with plugin_root must be ACCEPTED
    sibling = plugin_root.parent / f"{plugin_root.name}_data"
    assert mod.validate_data_dir_candidate(str(sibling), plugin_root=plugin_root, home=fake_home) == sibling.resolve()

    # Case-insensitive filesystem guard (macOS APFS): uppercased existing/non-existent path inside plugin_root rejected
    upper_root = plugin_root.parent / plugin_root.name.upper()
    if upper_root.exists() and os.path.samefile(upper_root, plugin_root):
        assert mod.validate_data_dir_candidate(str(upper_root / "server"), plugin_root=plugin_root, home=fake_home) is None
        assert mod.validate_data_dir_candidate(str(upper_root / "new_sub"), plugin_root=plugin_root, home=fake_home) is None


def test_default_data_dir_and_resolve_data_dir_precedence_and_runtime_parity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from financial_planner import runtime

    mod = _load_launcher()
    plugin_root = tmp_path / "plugin"
    plugin_root.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    custom_env_dir = tmp_path / "env_data"
    plugin_data_env = tmp_path / "plugin_data_env"
    explicit_arg_dir = tmp_path / "explicit_arg"

    # Explicit valid --data-dir beats both FINANCIAL_PLANNER_DATA_DIR and PLUGIN_DATA
    assert (
        mod.resolve_data_dir(
            str(explicit_arg_dir),
            plugin_root=plugin_root,
            env={"FINANCIAL_PLANNER_DATA_DIR": str(custom_env_dir), "PLUGIN_DATA": str(plugin_data_env)},
            platform="linux",
            home=home,
        )
        == explicit_arg_dir.resolve()
    )

    # Explicit FINANCIAL_PLANNER_DATA_DIR wins over PLUGIN_DATA
    assert (
        mod.default_data_dir(
            plugin_root=plugin_root,
            env={"FINANCIAL_PLANNER_DATA_DIR": str(custom_env_dir), "PLUGIN_DATA": str(plugin_data_env)},
            platform="linux",
            home=home,
        )
        == custom_env_dir.resolve()
    )

    # Whitespace/poisoned FINANCIAL_PLANNER_DATA_DIR falls through to valid PLUGIN_DATA
    for bad in ("   ", "/", "$PLUGIN_DATA/sub", "relative/dir"):
        assert (
            mod.default_data_dir(
                plugin_root=plugin_root,
                env={"FINANCIAL_PLANNER_DATA_DIR": bad, "PLUGIN_DATA": str(plugin_data_env)},
                platform="linux",
                home=home,
            )
            == plugin_data_env.resolve()
        )

    # POSIX default
    assert (
        mod.default_data_dir(plugin_root=plugin_root, env={}, platform="darwin", home=home)
        == (home / ".local" / "share" / "financial-planner").resolve()
    )

    # Windows LOCALAPPDATA, blank whitespace fallback, and invalid LOCALAPPDATA fallback
    local_app_data = str(tmp_path / "LocalAppData")
    assert (
        mod.default_data_dir(
            plugin_root=plugin_root,
            env={"LOCALAPPDATA": local_app_data},
            platform="win32",
            home=home,
        )
        == (Path(local_app_data) / "financial-planner").resolve()
    )
    assert (
        mod.default_data_dir(plugin_root=plugin_root, env={"LOCALAPPDATA": "   "}, platform="win32", home=home)
        == (home / "AppData" / "Local" / "financial-planner").resolve()
    )
    assert (
        mod.default_data_dir(
            plugin_root=plugin_root,
            env={"LOCALAPPDATA": str(plugin_root)},
            platform="win32",
            home=home,
        )
        == (home / "AppData" / "Local" / "financial-planner").resolve()
    )

    # Symlinked default fallback pointing inside plugin_root is rejected with ValueError
    if sys.platform != "win32":
        (plugin_root / "server").mkdir(exist_ok=True)
        bad_home = tmp_path / "bad_home"
        link_parent = bad_home / ".local" / "share"
        link_parent.mkdir(parents=True)
        (link_parent / "financial-planner").symlink_to(plugin_root / "server")
        with pytest.raises(ValueError, match="unsafe location"):
            mod.default_data_dir(plugin_root=plugin_root, env={}, platform="darwin", home=bad_home)

    # Parity check with financial_planner.runtime.default_data_dir() & resolve_data_dir_arg()
    # using REPO_ROOT so shared plugin_root containment is verified directly.
    monkeypatch.setenv("FINANCIAL_PLANNER_DATA_DIR", "   ")
    monkeypatch.setenv("PLUGIN_DATA", str(plugin_data_env))
    assert runtime.default_data_dir().resolve() == mod.default_data_dir(
        plugin_root=REPO_ROOT, env=os.environ, platform=sys.platform
    )
    monkeypatch.delenv("FINANCIAL_PLANNER_DATA_DIR", raising=False)
    monkeypatch.delenv("PLUGIN_DATA", raising=False)
    assert runtime.default_data_dir().resolve() == mod.default_data_dir(
        plugin_root=REPO_ROOT, env=os.environ, platform=sys.platform
    )
    for unsafe_val in (
        "relative/dir",
        "$PLUGIN_DATA/sub",
        "$PLUGIN_ROOT/bar",
        "~",
        "~/",
        "/tmp/bad\nline",
        "C:rel",
        str(Path(REPO_ROOT.resolve().anchor)),
        str(Path.home()),
        str(REPO_ROOT / "server"),
        str(tmp_path / "does_not_exist" / ".." / "plugin"),
        str(Path.home() / "does_not_exist" / ".."),
        "/tmp/foo/../../",
    ):
        monkeypatch.setenv("FINANCIAL_PLANNER_DATA_DIR", unsafe_val)
        assert runtime.default_data_dir().resolve() == mod.default_data_dir(
            plugin_root=REPO_ROOT, env=os.environ, platform=sys.platform
        ), unsafe_val
        monkeypatch.delenv("FINANCIAL_PLANNER_DATA_DIR", raising=False)
        assert runtime.resolve_data_dir_arg(unsafe_val).resolve() == mod.resolve_data_dir(
            unsafe_val, plugin_root=REPO_ROOT, env=os.environ, platform=sys.platform
        ), unsafe_val
    # Sibling sharing prefix with REPO_ROOT is accepted by both
    repo_sibling = REPO_ROOT.parent / f"{REPO_ROOT.name}_data_check"
    assert runtime.resolve_data_dir_arg(repo_sibling).resolve() == mod.resolve_data_dir(
        str(repo_sibling), plugin_root=REPO_ROOT, env=os.environ, platform=sys.platform
    )
    assert runtime.resolve_data_dir_arg(repo_sibling).resolve() == repo_sibling.resolve()
    if sys.platform != "win32":
        rt_loop_a = tmp_path / "rt_loop_a"
        rt_loop_b = tmp_path / "rt_loop_b"
        rt_loop_a.symlink_to(rt_loop_b)
        rt_loop_b.symlink_to(rt_loop_a)
        assert runtime.resolve_data_dir_arg(rt_loop_a / "sub").resolve() == mod.resolve_data_dir(
            str(rt_loop_a / "sub"), plugin_root=REPO_ROOT, env=os.environ, platform=sys.platform
        )


def test_build_launch_spec_sanitizes_env_uses_frozen_and_handles_flags(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mod = _load_launcher()
    plugin_root = tmp_path / "plugin"
    (plugin_root / "server").mkdir(parents=True)
    (plugin_root / "server" / "pyproject.toml").write_text("[project]\nname='x'\n", encoding="utf-8")
    home = tmp_path / "home"
    home.mkdir()
    fake_uv = tmp_path / "bin" / "uv"
    fake_uv.parent.mkdir(parents=True)
    fake_uv.write_text("#!/bin/sh\n", encoding="utf-8")
    fake_uv.chmod(0o755)
    monkeypatch.setattr(mod, "find_uv_binary", lambda *_a, **_kw: str(fake_uv))

    # Offline mode + env sanitization + leading `--` stripped
    uv_bin, cmd, child_env, data_dir = mod.build_launch_spec(
        [
            "--plugin-root",
            str(plugin_root),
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
        str(plugin_root.resolve() / "server"),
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
    _uv_bin, cmd_default, env_default, _data_dir = mod.build_launch_spec(
        ["--plugin-root", str(plugin_root), "--data-dir", "", "--data", "x", "--uv", "y"],
        env={"PATH": str(fake_uv.parent), "PYTHONUTF8": "0", "UV_NO_PROGRESS": "0"},
        platform="darwin",
        home=home,
    )
    assert "--offline" not in cmd_default
    assert cmd_default[-4:] == ["--data", "x", "--uv", "y"]
    assert env_default["PYTHONUTF8"] == "0"
    assert env_default["UV_NO_PROGRESS"] == "0"

    # main.cli() must also set allow_abbrev=False so forwarded `--data` cannot override `--data-dir`
    from financial_planner import main as fp_main

    with pytest.raises(SystemExit) as exc_info:
        fp_main.cli(["--data-dir", str(expected_data_dir), "--data", str(tmp_path / "override")])
    assert exc_info.value.code == 2

    # Duplicate --data-dir after `--` is rejected to prevent venv/ledger split
    for dup_args in (["--data-dir", "/tmp/other"], ["--data-dir=/tmp/other"]):
        with pytest.raises(ValueError, match="Duplicate `--data-dir`"):
            mod.build_launch_spec(
                ["--plugin-root", str(plugin_root), "--data-dir", "", "--", *dup_args],
                env={"PATH": str(fake_uv.parent)},
                platform="darwin",
                home=home,
            )


def test_find_uv_binary_path_hardening_and_missing_uv_returns_127(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    mod = _load_launcher()
    empty_home = tmp_path / "empty_home"
    empty_home.mkdir()
    outside = tmp_path / "cwd_poison"
    outside.mkdir()
    monkeypatch.chdir(outside)

    # Relative `.` / empty PATH entry must NOT execute ./uv from CWD
    poison_uv = outside / "uv"
    poison_uv.write_text("#!/bin/sh\n", encoding="utf-8")
    poison_uv.chmod(0o755)
    orig_is_file = Path.is_file
    monkeypatch.setattr(
        Path,
        "is_file",
        lambda self: False if str(self) in {"/opt/homebrew/bin/uv", "/usr/local/bin/uv"} else orig_is_file(self),
    )
    assert mod.find_uv_binary({"PATH": ".:"}, platform="linux", home=empty_home) is None
    assert mod.find_uv_binary({}, platform="linux", home=empty_home) is None

    # Non-executable ~/.local/bin/uv (0o644) is rejected on POSIX
    fake_uv = empty_home / ".local" / "bin" / "uv"
    fake_uv.parent.mkdir(parents=True)
    fake_uv.write_text("#!/bin/sh\n", encoding="utf-8")
    if sys.platform != "win32":
        fake_uv.chmod(0o644)
        assert mod.find_uv_binary({"PATH": ""}, platform="linux", home=empty_home) is None

    # Executable ~/.local/bin/uv is located as fallback when absent from PATH
    fake_uv.chmod(0o755)
    assert mod.find_uv_binary({"PATH": ""}, platform="linux", home=empty_home) == str(fake_uv)

    # Absolute PATH entry wins over fallback location
    abs_bin = tmp_path / "abs_bin"
    abs_bin.mkdir()
    path_uv = abs_bin / "uv"
    path_uv.write_text("#!/bin/sh\n", encoding="utf-8")
    path_uv.chmod(0o755)
    assert mod.find_uv_binary({"PATH": str(abs_bin)}, platform="linux", home=empty_home) == str(path_uv)

    # Windows fallback probe locates ~/.local/bin/uv.exe
    win_uv = empty_home / ".local" / "bin" / "uv.exe"
    win_uv.write_bytes(b"")
    win_uv.chmod(0o755)
    assert mod.find_uv_binary({"PATH": ""}, platform="win32", home=empty_home) == str(win_uv)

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
        # Tightens an existing 0o755 directory to 0o700
        target.mkdir(mode=0o755)
        mod.ensure_private_data_dir(target, platform="darwin")
        assert stat.S_IMODE(target.stat().st_mode) == 0o700

        # Fails closed on symlinks (never chmods target and raises OSError/ELOOP)
        real_dir = tmp_path / "real_0755"
        real_dir.mkdir()
        os.chmod(real_dir, 0o755)  # noqa: S103
        sym = tmp_path / "sym_data"
        sym.symlink_to(real_dir)
        with pytest.raises(OSError, match="symlink"):
            mod.ensure_private_data_dir(sym, platform="darwin")
        assert stat.S_IMODE(real_dir.stat().st_mode) == 0o755

        # Skips chmod when platform="win32"
        win_target = tmp_path / "win_0755"
        win_target.mkdir()
        os.chmod(win_target, 0o755)  # noqa: S103
        mod.ensure_private_data_dir(win_target, platform="win32")
        assert stat.S_IMODE(win_target.stat().st_mode) == 0o755

    # Mocked main() verifies ensure_private_data_dir runs before POSIX os.execve
    events: list[tuple[str, Any]] = []
    fake_uv = str(tmp_path / "uv")
    fake_cmd = [fake_uv, "--help"]
    fake_env = {"UV_PROJECT_ENVIRONMENT": str(target / "venv")}
    monkeypatch.setattr(mod, "build_launch_spec", lambda _argv: (fake_uv, fake_cmd, fake_env, target))
    monkeypatch.setattr(mod, "ensure_private_data_dir", lambda d: events.append(("mkdir", d)))
    monkeypatch.setattr(mod.sys, "platform", "linux")
    monkeypatch.setattr(mod.os, "execve", lambda exe, cmd, env: events.append(("execve", (exe, cmd, env))))
    assert mod.main([]) == 127
    assert events == [("mkdir", target), ("execve", (os.path.abspath(fake_uv), fake_cmd, fake_env))]

    # Mocked main() verifies Windows subprocess.run returncode and KeyboardInterrupt -> 0
    monkeypatch.setattr(mod.sys, "platform", "win32")
    monkeypatch.setattr(mod.subprocess, "run", lambda cmd, env, check: subprocess.CompletedProcess(cmd, 42))
    assert mod.main([]) == 42

    def _raise_kbd(_cmd: Any, env: Any, check: Any) -> Any:
        raise KeyboardInterrupt

    monkeypatch.setattr(mod.subprocess, "run", _raise_kbd)
    assert mod.main([]) == 0

    # Mocked main() verifies ValueError -> exit 1, mkdir OSError -> exit 1, execve/subprocess OSError -> exit 126
    def _raise_val(_argv: Any) -> Any:
        raise ValueError("unsafe data dir")

    monkeypatch.setattr(mod, "build_launch_spec", _raise_val)
    assert mod.main([]) == 1
    assert "unsafe data dir" in capsys.readouterr().err

    monkeypatch.setattr(mod, "build_launch_spec", lambda _argv: (fake_uv, fake_cmd, fake_env, target))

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

    # Create a real broken VIRTUAL_ENV (with pyvenv.cfg + failing python) to verify
    # mcp_config.json's `VIRTUAL_ENV: ""` neutralizes it before outer `uv run` executes.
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
        assert (fallback_data_dir / "venv").is_dir()
        if sys.platform != "win32":
            assert stat.S_IMODE(fallback_data_dir.stat().st_mode) == 0o700


def test_mcp_config_launcher_exits_zero_on_sigterm(tmp_path: Path) -> None:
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

    # Warm the isolated venv first so the SIGTERM test checks steady-state exit 0.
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

        proc.send_signal(signal.SIGTERM)
        rc = proc.wait(timeout=10)
        stderr_out = proc.stderr.read().decode("utf-8", errors="replace") if proc.stderr else ""
        assert rc == 0, f"Expected clean exit 0 on SIGTERM, got {rc}; stderr={stderr_out}"
        assert "Traceback" not in stderr_out
        assert "error:" not in stderr_out.lower()
        assert "exit status" not in stderr_out.lower()
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)
        for pipe in (proc.stdin, proc.stdout, proc.stderr):
            if pipe is not None:
                pipe.close()
