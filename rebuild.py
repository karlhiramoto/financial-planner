#!/usr/bin/env python3
# /// script
# requires-python = ">=3.10"
# dependencies = []
# ///
"""Cross-platform setup and rebuild script for Financial Planner (Windows, macOS, Linux).

Supports both fresh installations after cloning and repeatable rebuilds after `git pull`.
Uses Python 3.10+ standard library only so it runs before any virtual environment exists.

Typical usage:
    python rebuild.py                 # Fresh install or post-git-pull rebuild
    python3 rebuild.py                # macOS / Linux
    ./rebuild.py                      # macOS / Linux (executable)
    uv run rebuild.py                 # Works anywhere uv is installed
    python rebuild.py --pull          # Run `git pull --ff-only`, then rebuild
    python rebuild.py --test          # Rebuild and run offline Python + UI test suites
    python rebuild.py --e2e           # Rebuild and run Playwright Chromium all-tabs E2E tests
    python rebuild.py --clean         # Wipe local .venv/node_modules/build outputs and rebuild
    python rebuild.py --register      # Register this checkout in ~/.gemini/config/plugins.json
    python rebuild.py --check-only    # Verify toolchains, build artifacts, and registration status

Privacy invariant:
    This script NEVER reads, modifies, or deletes `${PLUGIN_DATA}`, `ledger.db`,
    `demo_ledger.db`, `profile.yaml`, `imports/`, or OS Keyring secrets.
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import http.client
import json
import os
import platform
import posixpath
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from html.parser import HTMLParser
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    CommandRunner = Callable[
        [Sequence[str], Path, dict[str, str] | None, bool, bool, str | None],
        "CommandResult",
    ]
    WhichFunc = Callable[[str], str | None]

MIN_PYTHON = (3, 10)
MIN_NODE = (22, 12)  # Vite 8 engines: ^20.19.0 || >=22.12.0

UI_BUNDLE_REL = Path("server") / "src" / "financial_planner" / "ui_dist" / "dashboard.html"
UI_BUNDLE_SOFT_LIMIT_BYTES = 2 * 1024 * 1024
UI_BUNDLE_HARD_LIMIT_BYTES = 10 * 1024 * 1024
NPM_LOCK_STAMP_FILENAME = ".fp-rebuild-lock.sha256"
REEXEC_GUARD_ENV = "_FP_REBUILD_REEXEC"

VERSION_TRIPLE_RE = re.compile(r"v?(\d+)\.(\d+)(?:\.(\d+))?")
NODE_VERSION_RE = re.compile(r"v?(\d+)(?:\.(\d+))?(?:\.(\d+))?")
WINDOWS_LOCK_ERROR_RE = re.compile(
    r"(?:os error 32|being used by another process)",
    re.IGNORECASE,
)

# Windows NTFS reparse tags for symlinks & junctions only (excludes OneDrive/Cloud IO_REPARSE_TAG_CLOUD*).
IO_REPARSE_TAG_MOUNT_POINT = getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", 0xA0000003)
IO_REPARSE_TAG_SYMLINK = getattr(stat, "IO_REPARSE_TAG_SYMLINK", 0xA000000C)
LINK_REPARSE_TAGS = frozenset({IO_REPARSE_TAG_MOUNT_POINT, IO_REPARSE_TAG_SYMLINK})


class RebuildError(RuntimeError):
    """Structured error with an explicit exit code for clean CLI reporting."""

    def __init__(self, message: str, *, exit_code: int = 1) -> None:
        super().__init__(message)
        self.exit_code = exit_code


@dataclass(frozen=True)
class CommandResult:
    returncode: int
    stdout: str = ""
    stderr: str = ""


@dataclass(frozen=True)
class ToolchainInfo:
    platform_name: str
    python_version: tuple[int, int, int]
    python_executable: str
    uv_path: str | None
    uv_version: str | None
    node_path: str | None
    node_version: str | None
    node_major: int | None
    npm_path: str | None
    npm_version: str | None
    npx_path: str | None
    npx_version: str | None
    git_path: str | None
    git_version: str | None
    python_on_path: str | None
    python_on_path_version: str | None


@dataclass(frozen=True)
class BundleCheckResult:
    path: Path
    exists: bool
    size_bytes: int
    csp_violations: tuple[str, ...]
    warnings: tuple[str, ...]
    errors: tuple[str, ...]

    @property
    def ok(self) -> bool:
        return self.exists and not self.errors


@dataclass(frozen=True)
class RegistrationStatus:
    # "auto_discovered" | "registered" | "would_register" | "duplicate_registration"
    # | "registered_elsewhere" | "not_registered" | "invalid_json"
    state: str
    plugins_json_path: Path
    plugin_name: str
    repo_dir_name: str
    parent_dir_posix: str
    is_worktree: bool
    other_path: str | None = None
    other_paths: tuple[str, ...] = ()
    error: str | None = None


@dataclass
class RebuildReport:
    steps_completed: list[str] = field(default_factory=list)
    steps_skipped: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    bundle_check: BundleCheckResult | None = None
    registration: RegistrationStatus | None = None


def detect_platform(system_name: str | None = None) -> str:
    raw = (system_name if system_name is not None else platform.system()).strip().lower()
    if raw.startswith("win"):
        return "windows"
    if raw == "darwin" or raw.startswith("mac"):
        return "macos"
    return "linux"


def _format_cmd(cmd: Sequence[str]) -> str:
    return " ".join(shlex.quote(str(part)) for part in cmd)


def _utf8_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = dict(os.environ)
    env["PYTHONUTF8"] = "1"
    if extra:
        env.update(extra)
    return env


def _safe_write_stdout(text: str) -> None:
    """Write text to stdout without raising UnicodeEncodeError on narrow console encodings."""
    try:
        sys.stdout.write(text)
    except UnicodeEncodeError:
        enc = getattr(sys.stdout, "encoding", None) or "ascii"
        sys.stdout.write(text.encode(enc, errors="replace").decode(enc, errors="replace"))
    sys.stdout.flush()


def default_command_runner(
    cmd: Sequence[str],
    cwd: Path,
    env: dict[str, str] | None = None,
    capture: bool = False,
    tee: bool = False,
    stdin_text: str | None = None,
) -> CommandResult:
    """Execute a subprocess safely with shell=False and UTF-8 encoding."""
    merged_env = _utf8_env(env)
    cmd_list = [str(part) for part in cmd]
    sys.stdout.flush()
    sys.stderr.flush()

    if tee:
        lines: list[str] = []
        with subprocess.Popen(  # noqa: S603
            cmd_list,
            cwd=str(cwd),
            env=merged_env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
        ) as proc:
            try:
                if proc.stdout is None:
                    raise RuntimeError("Subprocess stdout pipe unavailable.")
                for line in proc.stdout:
                    _safe_write_stdout(line)
                    lines.append(line)
                proc.wait()
            except BaseException:
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait()
                raise
            returncode = proc.returncode
        return CommandResult(returncode=returncode, stdout="".join(lines), stderr="")

    if capture:
        completed = subprocess.run(  # noqa: S603
            cmd_list,
            cwd=str(cwd),
            env=merged_env,
            input=stdin_text,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        return CommandResult(
            returncode=completed.returncode,
            stdout=completed.stdout,
            stderr=completed.stderr,
        )

    completed_raw = subprocess.run(  # noqa: S603
        cmd_list,
        cwd=str(cwd),
        env=merged_env,
        check=False,
    )
    return CommandResult(returncode=completed_raw.returncode)


def _install_hint(tool: str, platform_name: str) -> str:
    hints: dict[str, dict[str, str]] = {
        "uv": {
            "windows": 'powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"  (or: winget install --id=astral-sh.uv -e)',
            "macos": "brew install uv  (or: curl -LsSf https://astral.sh/uv/install.sh | sh)",
            "linux": "curl -LsSf https://astral.sh/uv/install.sh | sh",
        },
        "node": {
            "windows": "winget install OpenJS.NodeJS.LTS  (or download Node.js 22.12+ LTS from https://nodejs.org/)",
            "macos": "brew install node@22  (or download Node.js 22.12+ LTS from https://nodejs.org/)",
            "linux": "Install Node.js 22.12+ LTS via nvm, NodeSource, or your distro package manager (https://nodejs.org/)",
        },
        "npm": {
            "windows": "npm ships with Node.js -- reinstall Node.js 22.12+ LTS (winget install OpenJS.NodeJS.LTS)",
            "macos": "npm ships with Node.js -- run `brew install node@22` or install from https://nodejs.org/",
            "linux": "Install npm alongside Node.js 22.12+ LTS (e.g., `sudo apt install nodejs npm` or use nvm)",
        },
        "git": {
            "windows": "winget install Git.Git",
            "macos": "xcode-select --install  (or: brew install git)",
            "linux": "Install git via your package manager (e.g., `sudo apt install git`)",
        },
    }
    return hints.get(tool, {}).get(platform_name, f"Install {tool} and ensure it is on PATH.")


def parse_node_major(version_text: str) -> int | None:
    match = NODE_VERSION_RE.search(version_text.strip())
    if not match:
        return None
    return int(match.group(1))


def parse_node_major_minor(version_text: str) -> tuple[int, int] | None:
    match = NODE_VERSION_RE.search(version_text.strip())
    if not match:
        return None
    return (int(match.group(1)), int(match.group(2) or 0))


def parse_python_version_tuple(version_text: str) -> tuple[int, int, int] | None:
    match = VERSION_TRIPLE_RE.search(version_text.strip())
    if not match:
        return None
    return (int(match.group(1)), int(match.group(2)), int(match.group(3) or 0))


def validate_repo_root(repo_root: Path) -> None:
    required = [
        repo_root / "plugin.json",
        repo_root / "server" / "pyproject.toml",
        repo_root / "ui" / "package.json",
    ]
    missing = [str(p.relative_to(repo_root)) for p in required if not p.is_file()]
    if missing:
        raise RebuildError(
            f"Repository root '{repo_root}' is missing expected project files: {', '.join(missing)}.",
            exit_code=2,
        )


def _probe_version(
    exe: str | None,
    args: Sequence[str],
    cwd: Path,
    runner: CommandRunner,
) -> str | None:
    if not exe:
        return None
    try:
        res = runner([exe, *args], cwd, None, True, False, None)
    except OSError:
        return None
    if res.returncode != 0:
        return None
    text = (res.stdout or res.stderr).strip()
    return text.splitlines()[0].strip() if text else None


def check_toolchains(
    repo_root: Path,
    *,
    need_server: bool,
    need_ui: bool,
    need_git: bool,
    need_npx: bool,
    platform_name: str | None = None,
    which: WhichFunc = shutil.which,
    runner: CommandRunner = default_command_runner,
    python_version: tuple[int, int, int] | None = None,
) -> tuple[ToolchainInfo, list[str], list[str]]:
    """Inspect installed toolchains and return (info, errors, warnings)."""
    plat = platform_name or detect_platform()
    py_ver = python_version if python_version is not None else sys.version_info[:3]

    uv_path = which("uv") if need_server else None
    node_path = which("node") if need_ui else None
    npm_path = which("npm") if need_ui else None
    npx_path = which("npx") if need_npx else None
    git_path = which("git") if need_git else None
    python_on_path = which("python") if need_server else None

    uv_version = _probe_version(uv_path, ["--version"], repo_root, runner) if need_server else None
    node_version = _probe_version(node_path, ["--version"], repo_root, runner) if need_ui else None
    node_major = parse_node_major(node_version) if node_version else None
    node_major_minor = parse_node_major_minor(node_version) if node_version else None
    npm_version = _probe_version(npm_path, ["--version"], repo_root, runner) if need_ui else None
    npx_version = _probe_version(npx_path, ["--version"], repo_root, runner) if need_npx else None
    git_version = _probe_version(git_path, ["--version"], repo_root, runner) if need_git else None
    python_on_path_version = (
        _probe_version(python_on_path, ["--version"], repo_root, runner) if (need_server and python_on_path) else None
    )

    errors: list[str] = []
    warnings: list[str] = []

    if py_ver < MIN_PYTHON:
        errors.append(
            f"Python {MIN_PYTHON[0]}.{MIN_PYTHON[1]}+ is required, "
            f"but found {py_ver[0]}.{py_ver[1]}.{py_ver[2]}."
        )

    if need_server and (not uv_path or uv_version is None):
        errors.append(f"`uv` is required to sync the Python MCP server.\n    Install: {_install_hint('uv', plat)}")

    if need_ui:
        if not node_path or node_version is None or node_major_minor is None:
            errors.append(
                f"Node.js {MIN_NODE[0]}.{MIN_NODE[1]}+ is required to build the MCP App UI.\n"
                f"    Install: {_install_hint('node', plat)}"
            )
        elif node_major_minor < MIN_NODE:
            errors.append(
                f"Node.js {MIN_NODE[0]}.{MIN_NODE[1]}+ is required, but found {node_version}.\n"
                f"    Upgrade: {_install_hint('node', plat)}"
            )
        if not npm_path or npm_version is None:
            errors.append(f"`npm` is required to install and build the UI.\n    Install: {_install_hint('npm', plat)}")

    if need_npx and (not npx_path or npx_version is None):
        errors.append(
            f"`npx` is required for Playwright browser installation.\n    Install: {_install_hint('npm', plat)}"
        )

    if need_git and (not git_path or git_version is None):
        errors.append(f"`git` is required for --pull.\n    Install: {_install_hint('git', plat)}")

    if need_server:
        path_py_tuple = parse_python_version_tuple(python_on_path_version) if python_on_path_version else None
        if not python_on_path or path_py_tuple is None:
            if plat == "windows":
                warnings.append(
                    "`python` on PATH is missing or not runnable (for example, Windows Store alias stub). "
                    "`hooks.json` invokes `python hooks/readonly_guard.py`; ensure Python 3.10+ is on PATH "
                    "as `python` for Antigravity's PreToolUse safety hook."
                )
            else:
                warnings.append(
                    "`python` was not found on PATH (only `python3` or uv-managed Python). "
                    "Antigravity's `hooks.json` invokes `python hooks/readonly_guard.py` (Claude Code hooks use `uv`); "
                    "ensure `python` is on PATH for Antigravity "
                    "(for example `python-is-python3` on Debian/Ubuntu or a `python -> python3` symlink on macOS)."
                )
        elif path_py_tuple < MIN_PYTHON:
            warnings.append(
                f"`python` on PATH resolved to {python_on_path_version}, which is older than "
                f"Python {MIN_PYTHON[0]}.{MIN_PYTHON[1]}+. Antigravity's `hooks.json` runs "
                "`python hooks/readonly_guard.py` and requires Python 3.10+ (Claude Code hooks use `uv`)."
            )

    info = ToolchainInfo(
        platform_name=plat,
        python_version=py_ver,
        python_executable=sys.executable,
        uv_path=uv_path,
        uv_version=uv_version,
        node_path=node_path,
        node_version=node_version,
        node_major=node_major,
        npm_path=npm_path,
        npm_version=npm_version,
        npx_path=npx_path,
        npx_version=npx_version,
        git_path=git_path,
        git_version=git_version,
        python_on_path=python_on_path,
        python_on_path_version=python_on_path_version,
    )
    return info, errors, warnings


def is_symlink_or_junction(path: Path) -> bool:
    """Return True if path is a POSIX symlink or a Windows symlink/NTFS junction.

    Deliberately ignores non-link Windows reparse points such as OneDrive cloud folders
    (`IO_REPARSE_TAG_CLOUD*`) so normal synced directories are never misclassified as junctions.
    """
    if path.is_symlink():
        return True
    isjunction_fn = getattr(os.path, "isjunction", None)
    if callable(isjunction_fn):
        try:
            if isjunction_fn(path):
                return True
        except OSError:
            return False
    if os.name == "nt":
        try:
            st = os.lstat(path)
        except OSError:
            return False
        reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400)
        if not (getattr(st, "st_file_attributes", 0) & reparse_flag):
            return False
        reparse_tag = getattr(st, "st_reparse_tag", 0)
        return reparse_tag in LINK_REPARSE_TAGS
    return False


def _rmtree_with_readonly_retry(target: Path) -> None:
    """shutil.rmtree that clears read-only bits on Windows/Unix before retrying once."""

    def _clear_readonly(func: Any, path_str: str, _exc: Any) -> None:
        try:
            mode = stat.S_IRWXU if os.path.isdir(path_str) else (stat.S_IWRITE | stat.S_IREAD)
            os.chmod(path_str, mode)
        except OSError:
            pass
        func(path_str)

    if sys.version_info >= (3, 12):
        shutil.rmtree(target, onexc=_clear_readonly)
    else:
        shutil.rmtree(target, onerror=_clear_readonly)


def _remove_path_safely(target: Path, repo_root: Path, *, dry_run: bool) -> bool:
    """Remove a build/cache directory strictly inside repo_root without following junctions/symlinks."""
    if target.name in ("", ".", ".."):
        raise RebuildError(f"Refusing to clean unsafe target path: {target}")

    resolved_root = repo_root.resolve()
    # Resolve parent (handles macOS /var -> /private/var and Windows short paths) without dereferencing target itself.
    candidate = target.parent.resolve() / target.name
    try:
        candidate.relative_to(resolved_root)
    except ValueError as exc:
        raise RebuildError(f"Refusing to clean path outside repository root: {target}") from exc

    is_link = is_symlink_or_junction(target)
    if not target.exists() and not is_link:
        return False

    if dry_run:
        print(f"  [dry-run] remove {target.relative_to(repo_root).as_posix()}")
        return True

    try:
        if target.is_symlink():
            target.unlink()
        elif is_link:
            # Windows NTFS directory junction: rmdir unlinks the junction without deleting its target.
            os.rmdir(target)
        elif target.is_dir():
            _rmtree_with_readonly_retry(target)
        else:
            target.unlink()
    except PermissionError as exc:
        raise RebuildError(
            f"Permission denied while removing '{target.relative_to(repo_root).as_posix()}': {exc}\n"
            "If Antigravity is currently running the Financial Planner MCP server, close Antigravity "
            "(or disable Financial Planner in Customizations) and retry."
        ) from exc
    except OSError as exc:
        raise RebuildError(
            f"Failed to remove '{target.relative_to(repo_root).as_posix()}': {exc}"
        ) from exc
    return True


def clean_build_artifacts(
    repo_root: Path,
    *,
    include_server: bool,
    include_ui: bool,
    dry_run: bool,
) -> list[str]:
    """Remove local build artifacts and virtualenvs inside repo_root (never touches ${PLUGIN_DATA})."""
    targets: list[Path] = []
    if include_server:
        targets.append(repo_root / "server" / ".venv")
    if include_ui:
        targets.extend(
            [
                repo_root / "ui" / "node_modules",
                repo_root / "ui" / "dist",
                repo_root / "ui" / ".vite",
                repo_root / "server" / "src" / "financial_planner" / "ui_dist",
            ]
        )

    removed: list[str] = []
    for target in targets:
        if _remove_path_safely(target, repo_root, dry_run=dry_run):
            removed.append(target.relative_to(repo_root).as_posix())
    return removed


def _parse_pyproject_scripts_fallback(text: str) -> list[str]:
    """Lightweight stdlib TOML `[project.scripts]` parser for Python 3.10 (before `tomllib`)."""
    names: list[str] = []
    in_scripts = False
    for raw_line in text.splitlines():
        line = raw_line.split("#", 1)[0].strip()
        if not line:
            continue
        if line.startswith("[") and line.endswith("]"):
            in_scripts = line == "[project.scripts]"
            continue
        if in_scripts and "=" in line:
            key = line.split("=", 1)[0].strip().strip('"').strip("'")
            if key:
                names.append(key)
    return sorted(names)


def _require_tool_path(path: str | None, tool_name: str) -> str:
    if not path:
        raise RebuildError(f"Required tool '{tool_name}' was not resolved in toolchain.")
    return path


def parse_pyproject_scripts(pyproject_path: Path) -> list[str]:
    """Extract console script names from `[project.scripts]` using stdlib only (Python 3.10+ compatible)."""
    text = pyproject_path.read_text(encoding="utf-8")
    if sys.version_info >= (3, 11):
        try:
            import tomllib  # Python 3.11+

            data = tomllib.loads(text)
            scripts = data.get("project", {}).get("scripts", {})
            if isinstance(scripts, dict):
                return sorted(str(k) for k in scripts)
        except ModuleNotFoundError:
            pass
    return _parse_pyproject_scripts_fallback(text)


def _match_locked_windows_launcher(output: str, expected_scripts: Sequence[str]) -> str | None:
    if not WINDOWS_LOCK_ERROR_RE.search(output) or not expected_scripts:
        return None
    lower_out = output.lower()
    for script_name in expected_scripts:
        exe_name = f"{script_name}.exe"
        if exe_name.lower() in lower_out:
            return exe_name
    return None


def _verify_windows_editable_venv_intact(
    repo_root: Path,
    uv_exe: str,
    expected_scripts: Sequence[str],
    runner: CommandRunner,
) -> bool:
    """Verify server/.venv has expected .exe launchers and editable financial_planner pointing into repo_root."""
    server_dir = repo_root / "server"
    scripts_dir = server_dir / ".venv" / "Scripts"
    if not scripts_dir.is_dir() or not expected_scripts:
        return False

    for script_name in expected_scripts:
        if not (scripts_dir / f"{script_name}.exe").is_file():
            return False

    probe = runner(
        [
            uv_exe,
            "run",
            "--no-sync",
            "--directory",
            str(server_dir),
            "python",
            "-c",
            "import financial_planner, pathlib; print(pathlib.Path(financial_planner.__file__).resolve())",
        ],
        repo_root,
        None,
        True,
        False,
        None,
    )
    if probe.returncode != 0 or not probe.stdout.strip():
        return False

    imported_path = Path(probe.stdout.strip().splitlines()[-1]).resolve()
    expected_src = (server_dir / "src" / "financial_planner").resolve()
    try:
        imported_path.relative_to(expected_src)
        return True
    except ValueError:
        return False


def sync_python_server(
    repo_root: Path,
    toolchain: ToolchainInfo,
    *,
    include_dev: bool,
    dry_run: bool,
    runner: CommandRunner = default_command_runner,
) -> list[str]:
    """Sync Python server dependencies via `uv sync`, handling Windows locked MCP launcher gracefully."""
    uv_path = _require_tool_path(toolchain.uv_path, "uv")
    server_dir = repo_root / "server"
    cmd = [uv_path, "sync", "--directory", str(server_dir)]
    if include_dev:
        cmd.extend(["--extra", "dev"])

    if dry_run:
        print(f"  [dry-run] {_format_cmd(cmd)}")
        return []

    use_windows_tee = toolchain.platform_name == "windows" and (server_dir / ".venv").is_dir()
    res = runner(cmd, repo_root, None, False, use_windows_tee, None)
    if res.returncode == 0:
        return []

    combined_output = f"{res.stdout}\n{res.stderr}"
    expected_scripts = parse_pyproject_scripts(server_dir / "pyproject.toml")
    locked_exe = _match_locked_windows_launcher(combined_output, expected_scripts) if use_windows_tee else None

    if locked_exe is not None:
        if _verify_windows_editable_venv_intact(repo_root, uv_path, expected_scripts, runner):
            print(
                f"[WARN] Antigravity (or another process) currently holds a file lock on "
                f"server/.venv/Scripts/{locked_exe}."
            )
            print(
                "       Editable package and console launchers already exist; syncing third-party "
                "dependencies with `--inexact --no-install-project`..."
            )
            fallback_cmd = [*cmd, "--inexact", "--no-install-project"]
            fallback_res = runner(fallback_cmd, repo_root, None, False, False, None)
            if fallback_res.returncode == 0:
                return [
                    f"Windows file lock on `server/.venv/Scripts/{locked_exe}` (likely running in Antigravity). "
                    "Third-party Python dependencies were synced and editable `server/src/` is linked, but `.exe` launchers "
                    "were left unchanged. Restart Antigravity (or toggle Financial Planner off/on) to load updated server code."
                ]
            raise RebuildError(
                f"Detected Windows file lock on `server/.venv/Scripts/{locked_exe}`, and the fallback "
                f"`uv sync --inexact --no-install-project` also failed with exit code {fallback_res.returncode}.\n"
                "Close Antigravity (or disable Financial Planner in Customizations), verify network/cache access, "
                "and re-run `python rebuild.py`."
            )

        raise RebuildError(
            f"Failed to sync Python environment because `server/.venv/Scripts/{locked_exe}` is locked by another process "
            "(typically Antigravity) and the existing editable environment needs a full project reinstall.\n"
            "Close Antigravity (or disable Financial Planner in Customizations), then re-run `python rebuild.py`.\n"
            "Tip: If you only need to rebuild the React dashboard UI, run `python rebuild.py --ui-only`."
        )

    raise RebuildError(f"`uv sync` failed with exit code {res.returncode}.")


def compute_ui_lock_fingerprint(
    ui_dir: Path,
    *,
    platform_name: str = "",
    machine: str | None = None,
    node_major: int | None = None,
) -> str:
    """Compute a deterministic SHA-256 fingerprint over lockfiles + OS/arch/Node major.

    Including OS/arch/Node major ensures switching between Windows and WSL/Linux on the same
    working copy triggers `npm ci` to install the matching native Rollup/esbuild binaries.
    """
    arch = (machine if machine is not None else platform.machine()).strip().lower()
    hasher = hashlib.sha256()
    env_tag = f"os={platform_name}|arch={arch}|node_major={node_major if node_major is not None else ''}"
    hasher.update(env_tag.encode("utf-8"))
    hasher.update(b"\0")
    for filename in ("package.json", "package-lock.json"):
        file_path = ui_dir / filename
        hasher.update(filename.encode("utf-8"))
        hasher.update(b"\0")
        if file_path.is_file():
            hasher.update(file_path.read_bytes())
        else:
            hasher.update(b"<missing>")
        hasher.update(b"\0")
    return hasher.hexdigest()


def _ui_build_binaries_present(ui_dir: Path, platform_name: str) -> bool:
    bin_dir = ui_dir / "node_modules" / ".bin"
    if not bin_dir.is_dir():
        return False
    for tool in ("tsc", "vite"):
        candidates = (f"{tool}.cmd", tool) if platform_name == "windows" else (tool,)
        if not any((bin_dir / candidate).exists() for candidate in candidates):
            return False
    return True


def should_install_ui_deps(
    ui_dir: Path,
    *,
    platform_name: str,
    force_npm: bool,
    node_major: int | None = None,
    machine: str | None = None,
) -> tuple[bool, str]:
    """Determine whether `npm ci` must run for ui/."""
    if force_npm:
        return True, "forced via --force-npm / --clean"

    node_modules = ui_dir / "node_modules"
    if not node_modules.is_dir():
        return True, "ui/node_modules does not exist"

    if not _ui_build_binaries_present(ui_dir, platform_name):
        return True, "ui/node_modules/.bin is missing tsc or vite"

    stamp_path = node_modules / NPM_LOCK_STAMP_FILENAME
    if not stamp_path.is_file():
        return True, "initial rebuild lockfile stamp not present yet"

    try:
        stored = stamp_path.read_text(encoding="utf-8").strip()
    except OSError:
        return True, "could not read existing lockfile stamp"

    current = compute_ui_lock_fingerprint(
        ui_dir,
        platform_name=platform_name,
        machine=machine,
        node_major=node_major,
    )
    if stored != current:
        return True, "package.json, package-lock.json, or host platform/Node changed"

    return False, "package-lock.json and host platform unchanged"


def install_ui_dependencies(
    repo_root: Path,
    toolchain: ToolchainInfo,
    *,
    force_npm: bool,
    dry_run: bool,
    runner: CommandRunner = default_command_runner,
    machine: str | None = None,
) -> tuple[bool, str]:
    """Install UI npm dependencies deterministically via `npm ci --include=dev` when needed.

    Returns (installed: bool, reason: str).
    """
    npm_path = _require_tool_path(toolchain.npm_path, "npm")
    ui_dir = repo_root / "ui"
    needs_install, reason = should_install_ui_deps(
        ui_dir,
        platform_name=toolchain.platform_name,
        force_npm=force_npm,
        node_major=toolchain.node_major,
        machine=machine,
    )
    if not needs_install:
        return False, reason

    node_modules = ui_dir / "node_modules"
    if is_symlink_or_junction(node_modules):
        # Unlink a worktree symlink/junction before npm ci so we never mutate the target checkout.
        _remove_path_safely(node_modules, repo_root, dry_run=dry_run)

    npm_subcmd = "ci" if (ui_dir / "package-lock.json").is_file() else "install"
    # Always pass --include=dev so NODE_ENV=production never omits tsc/vite/vitest devDependencies.
    cmd = [npm_path, npm_subcmd, "--include=dev"]
    if dry_run:
        print(f"  [dry-run] (in ui/) {_format_cmd(cmd)}")
        return True, reason

    res = runner(cmd, ui_dir, None, False, False, None)
    if res.returncode != 0:
        raise RebuildError(f"`npm {npm_subcmd} --include=dev` failed in ui/ with exit code {res.returncode}.")

    if node_modules.is_dir() and not is_symlink_or_junction(node_modules):
        fingerprint = compute_ui_lock_fingerprint(
            ui_dir,
            platform_name=toolchain.platform_name,
            machine=machine,
            node_major=toolchain.node_major,
        )
        try:
            (node_modules / NPM_LOCK_STAMP_FILENAME).write_text(f"{fingerprint}\n", encoding="utf-8")
        except OSError as exc:
            raise RebuildError(f"Failed to write UI lockfile stamp in '{node_modules}': {exc}") from exc

    return True, reason


def build_ui_bundle(
    repo_root: Path,
    toolchain: ToolchainInfo,
    *,
    dry_run: bool,
    runner: CommandRunner = default_command_runner,
) -> None:
    """Build the single-file MCP App HTML bundle (`tsc --noEmit && vite build`)."""
    npm_path = _require_tool_path(toolchain.npm_path, "npm")
    ui_dir = repo_root / "ui"
    cmd = [npm_path, "run", "build"]
    if dry_run:
        print(f"  [dry-run] (in ui/) {_format_cmd(cmd)}")
        return

    res = runner(cmd, ui_dir, None, False, False, None)
    if res.returncode != 0:
        raise RebuildError(f"`npm run build` failed in ui/ with exit code {res.returncode}.")


class _BundleCspHtmlParser(HTMLParser):
    """HTMLParser inspector that checks every attribute occurrence (first-attribute-wins safe)."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.violations: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag_lower = tag.lower()
        if tag_lower == "script":
            for k, v in attrs:
                if k.lower() in {"src", "href", "xlink:href"} and (v or "").strip():
                    self.violations.append(
                        f"Found non-inlined <script {k.lower()}={(v or '').strip()!r}> tag (violates Antigravity single-file CSP)."
                    )
        elif tag_lower == "link":
            for k, v in attrs:
                if k.lower() == "href":
                    href = (v or "").strip()
                    if href and not href.lower().startswith("data:"):
                        self.violations.append(
                            f"Found non-inlined <link href={href!r}> tag (violates Antigravity single-file CSP)."
                        )
        elif tag_lower == "base":
            for k, v in attrs:
                if k.lower() == "href" and (v or "").strip():
                    self.violations.append(
                        f"Found <base href={(v or '').strip()!r}> tag (violates Antigravity single-file CSP)."
                    )
        elif tag_lower in {"iframe", "frame", "embed"}:
            for k, v in attrs:
                kl = k.lower()
                if kl == "src" and (v or "").strip():
                    self.violations.append(
                        f"Found <{tag_lower} src={(v or '').strip()!r}> tag (violates Antigravity single-file CSP)."
                    )
                elif tag_lower == "iframe" and kl == "srcdoc":
                    self.violations.append("Found <iframe srcdoc=...> tag (violates Antigravity single-file CSP).")
        elif tag_lower == "object":
            for k, v in attrs:
                if k.lower() == "data" and (v or "").strip():
                    self.violations.append(
                        f"Found <object data={(v or '').strip()!r}> tag (violates Antigravity single-file CSP)."
                    )
        elif tag_lower == "meta":
            is_refresh = any(k.lower() == "http-equiv" and (v or "").strip().lower() == "refresh" for k, v in attrs)
            if is_refresh:
                self.violations.append("Found <meta http-equiv='refresh'> redirect tag.")


def verify_ui_bundle(repo_root: Path) -> BundleCheckResult:
    """Verify the built single-file dashboard.html exists, fits Antigravity limits, and obeys CSP."""
    bundle_path = repo_root / UI_BUNDLE_REL
    if not bundle_path.is_file():
        return BundleCheckResult(
            path=bundle_path,
            exists=False,
            size_bytes=0,
            csp_violations=(),
            warnings=(),
            errors=(f"Built UI bundle not found at {UI_BUNDLE_REL.as_posix()}.",),
        )

    raw_bytes = bundle_path.read_bytes()
    size_bytes = len(raw_bytes)
    html = raw_bytes.decode("utf-8", errors="replace")

    errors: list[str] = []
    warnings: list[str] = []

    if size_bytes == 0:
        errors.append("Built UI bundle is empty (0 bytes).")
    if size_bytes >= UI_BUNDLE_HARD_LIMIT_BYTES:
        errors.append(
            f"Built UI bundle is {size_bytes / (1024 * 1024):.2f} MiB, exceeding Antigravity's 10 MiB MCP resource limit."
        )
    elif size_bytes >= UI_BUNDLE_SOFT_LIMIT_BYTES:
        warnings.append(
            f"Built UI bundle is {size_bytes / (1024 * 1024):.2f} MiB (above the 2.00 MiB design target)."
        )

    parser = _BundleCspHtmlParser()
    parser.feed(html)
    parser.close()
    csp_violations = tuple(parser.violations)
    errors.extend(csp_violations)

    return BundleCheckResult(
        path=bundle_path,
        exists=True,
        size_bytes=size_bytes,
        csp_violations=csp_violations,
        warnings=tuple(warnings),
        errors=tuple(errors),
    )


def verify_server_smoke(
    repo_root: Path,
    toolchain: ToolchainInfo,
    *,
    dry_run: bool,
    runner: CommandRunner = default_command_runner,
) -> None:
    """Run fast, strictly offline smoke checks on the MCP server CLI and PreToolUse/SessionStart hooks."""
    uv_path = _require_tool_path(toolchain.uv_path, "uv")
    server_dir = repo_root / "server"
    mcp_cmd = [
        uv_path,
        "run",
        "--no-sync",
        "--directory",
        str(server_dir),
        "financial-planner-mcp",
        "--help",
    ]
    hook_path = repo_root / "hooks" / "readonly_guard.py"
    if not hook_path.is_file():
        raise RebuildError(
            f"Required PreToolUse read-only safety hook is missing at '{hook_path.relative_to(repo_root).as_posix()}'."
        )
    session_rules_path = repo_root / "hooks" / "session_rules.py"
    if not session_rules_path.is_file():
        raise RebuildError(
            "Required Claude Code SessionStart rules hook is missing at "
            f"'{session_rules_path.relative_to(repo_root).as_posix()}'."
        )
    hook_cmd = [toolchain.python_executable, str(hook_path)]
    # Match `.claude-plugin/plugin.json` verbatim: anchor `uv` to `<repo>/server` with `--no-sync`
    # and run `python -I` so user-repo `.venv` / `VIRTUAL_ENV` / `PYTHONPATH` are never used.
    uv_hook_prefix = [
        uv_path,
        "run",
        "--quiet",
        "--no-config",
        "--offline",
        "--no-sync",
        "--directory",
        str(server_dir),
        "python",
        "-I",
    ]
    claude_hook_cmd = [*uv_hook_prefix, str(hook_path), "--format", "claude"]
    session_rules_cmd = [*uv_hook_prefix, str(session_rules_path)]

    if dry_run:
        print(f"  [dry-run] {_format_cmd(mcp_cmd)}")
        print(f"  [dry-run] {_format_cmd(hook_cmd)} < PreToolUse allow + deny JSON probes")
        print(f"  [dry-run] {_format_cmd(claude_hook_cmd)} < Claude Code PreToolUse probes")
        print(f"  [dry-run] {_format_cmd(session_rules_cmd)} < Claude Code SessionStart probe")
        return

    res = runner(mcp_cmd, repo_root, None, True, False, None)
    if res.returncode != 0:
        detail = (res.stderr or res.stdout).strip()
        raise RebuildError(f"MCP server CLI smoke check failed (exit {res.returncode}):\n{detail}")

    probes = (
        (
            "allow",
            json.dumps({"toolCall": {"name": "open_financial_dashboard", "args": {}}}),
        ),
        (
            "deny",
            json.dumps({"toolCall": {"name": "ibkr_place_order", "args": {}}}),
        ),
    )
    for expected_decision, probe_payload in probes:
        hook_res = runner(hook_cmd, repo_root, None, True, False, probe_payload)
        if hook_res.returncode != 0:
            detail = (hook_res.stderr or hook_res.stdout).strip()
            raise RebuildError(f"Safety hook smoke check failed (exit {hook_res.returncode}):\n{detail}")
        try:
            decision = json.loads(hook_res.stdout)
        except json.JSONDecodeError as exc:
            raise RebuildError(
                f"Safety hook returned non-JSON output during smoke check: {hook_res.stdout!r}"
            ) from exc
        if decision.get("decision") != expected_decision:
            raise RebuildError(
                f"Safety hook returned unexpected smoke-check decision "
                f"(expected {expected_decision!r}): {decision!r}"
            )

    # Claude Code format: deny -> hookSpecificOutput.permissionDecision; no objection -> no output at all
    # (an explicit `allow` would skip Claude Code's own permission prompt).
    claude_probes = (
        (None, {"hook_event_name": "PreToolUse", "tool_name": "mcp__plugin_financial-planner_planner__open_financial_dashboard", "tool_input": {}}),
        ("deny", {"hook_event_name": "PreToolUse", "tool_name": "mcp__ibkr__place_order", "tool_input": {}}),
    )
    for expected_claude, claude_payload in claude_probes:
        hook_res = runner(claude_hook_cmd, repo_root, None, True, False, json.dumps(claude_payload))
        if hook_res.returncode != 0:
            detail = (hook_res.stderr or hook_res.stdout).strip()
            raise RebuildError(f"Claude Code safety hook smoke check failed (exit {hook_res.returncode}):\n{detail}")
        out = (hook_res.stdout or "").strip()
        if expected_claude is None:
            if out:
                raise RebuildError(f"Claude Code safety hook must print nothing for allowed tools, got: {out!r}")
            continue
        try:
            got = json.loads(out).get("hookSpecificOutput", {}).get("permissionDecision")
        except (json.JSONDecodeError, AttributeError) as exc:
            raise RebuildError(f"Claude Code safety hook returned non-JSON output: {out!r}") from exc
        if got != expected_claude:
            raise RebuildError(
                f"Claude Code safety hook returned unexpected decision (expected {expected_claude!r}): {out!r}"
            )

    session_res = runner(
        session_rules_cmd,
        repo_root,
        None,
        True,
        False,
        json.dumps({"hook_event_name": "SessionStart", "source": "startup"}),
    )
    if session_res.returncode != 0:
        detail = (session_res.stderr or session_res.stdout).strip()
        raise RebuildError(f"Claude Code SessionStart hook smoke check failed (exit {session_res.returncode}):\n{detail}")
    try:
        session_out = json.loads((session_res.stdout or "").strip())
        session_spec = session_out.get("hookSpecificOutput", {})
        if session_spec.get("hookEventName") != "SessionStart" or not str(
            session_spec.get("additionalContext") or ""
        ).strip():
            raise ValueError("missing SessionStart additionalContext")
    except (json.JSONDecodeError, AttributeError, ValueError) as exc:
        raise RebuildError(
            f"Claude Code SessionStart hook returned invalid output: {session_res.stdout!r}"
        ) from exc


def _normalize_path_for_compare(raw_path: str | Path, platform_name: str) -> str:
    raw_str = str(raw_path).strip()
    if raw_str.startswith("~"):
        raw_str = os.path.expanduser(raw_str)
    text = raw_str.replace("\\", "/")

    # Handle Windows drive-letter paths (e.g. "C:/Users/your-user/Work/../Work/" or "C://")
    if len(text) >= 2 and text[1] == ":" and text[0].isalpha():
        drive = text[:2]
        rest = text[2:]
        if rest:
            # Collapse multiple leading slashes so POSIX's `//` rule doesn't turn "C://" into "C://".
            norm_rest = posixpath.normpath("/" + rest.lstrip("/"))
            text = f"{drive}{norm_rest}"
        else:
            text = f"{drive}/"
    elif text:
        text = posixpath.normpath(text)
        if text == "//":
            text = "/"

    if platform_name == "windows":
        text = text.lower()
    return text


def _same_dir_name(a: str, b: str, platform_name: str) -> bool:
    if platform_name == "windows":
        return a.lower() == b.lower()
    return a == b


def is_git_worktree(repo_root: Path) -> bool:
    """Return True when repo_root appears to be a secondary git worktree rather than the primary clone."""
    dot_git = repo_root / ".git"
    if dot_git.is_file():
        return True
    return repo_root.parent.name == ".worktrees"


def read_plugin_name(plugin_dir: Path) -> str:
    manifest = plugin_dir / "plugin.json"
    if manifest.is_file():
        try:
            data = json.loads(manifest.read_text(encoding="utf-8-sig"))
            name = data.get("name")
            if isinstance(name, str) and name.strip():
                return name.strip()
        except (OSError, json.JSONDecodeError):
            pass
    return plugin_dir.name


def default_plugins_json_path(home: Path | None = None) -> Path:
    base = home if home is not None else Path.home()
    return base / ".gemini" / "config" / "plugins.json"


def default_auto_plugins_dir(home: Path | None = None) -> Path:
    base = home if home is not None else Path.home()
    return base / ".gemini" / "config" / "plugins"


def _entry_child_claims_plugin(entry_dir: Path, child_name: str, plugin_name: str, platform_name: str) -> bool:
    if _same_dir_name(child_name, plugin_name, platform_name):
        return True
    child_manifest = entry_dir / child_name / "plugin.json"
    if child_manifest.is_file():
        return _same_dir_name(read_plugin_name(entry_dir / child_name), plugin_name, platform_name)
    return False


def _wildcard_entry_claims_plugin(entry_dir: Path, plugin_name: str, platform_name: str) -> bool:
    if not entry_dir.is_dir():
        return False
    try:
        children = list(entry_dir.iterdir())
    except OSError:
        return False
    for child in children:
        if child.is_dir() and (child / "plugin.json").is_file():
            if _same_dir_name(read_plugin_name(child), plugin_name, platform_name):
                return True
    return False


def check_plugin_registration(
    repo_root: Path,
    *,
    platform_name: str | None = None,
    plugins_json_path: Path | None = None,
    auto_plugins_dir: Path | None = None,
) -> RegistrationStatus:
    """Read-only inspection of Antigravity global plugin registration and duplicate collisions."""
    plat = platform_name or detect_platform()
    resolved_repo = repo_root.resolve()
    parent_posix = resolved_repo.parent.as_posix()
    repo_dir_name = resolved_repo.name
    plugin_name = read_plugin_name(resolved_repo)
    worktree = is_git_worktree(resolved_repo)
    cfg_path = plugins_json_path if plugins_json_path is not None else default_plugins_json_path()
    auto_dir = auto_plugins_dir if auto_plugins_dir is not None else default_auto_plugins_dir()

    target_parent_norm = _normalize_path_for_compare(parent_posix, plat)
    auto_dir_resolved = auto_dir.resolve()
    auto_dir_norm = _normalize_path_for_compare(auto_dir_resolved, plat)

    is_auto_discovered = target_parent_norm == auto_dir_norm
    other_matches: list[str] = []

    # Check whether another copy already sits in the auto-discovered ~/.gemini/config/plugins/ directory.
    if not is_auto_discovered and _wildcard_entry_claims_plugin(auto_dir_resolved, plugin_name, plat):
        other_matches.append(auto_dir_resolved.as_posix())

    if not cfg_path.is_file():
        if is_auto_discovered:
            return RegistrationStatus(
                state="auto_discovered",
                plugins_json_path=cfg_path,
                plugin_name=plugin_name,
                repo_dir_name=repo_dir_name,
                parent_dir_posix=parent_posix,
                is_worktree=worktree,
            )
        if other_matches:
            return RegistrationStatus(
                state="registered_elsewhere",
                plugins_json_path=cfg_path,
                plugin_name=plugin_name,
                repo_dir_name=repo_dir_name,
                parent_dir_posix=parent_posix,
                is_worktree=worktree,
                other_path=other_matches[0],
                other_paths=tuple(other_matches),
            )
        return RegistrationStatus(
            state="not_registered",
            plugins_json_path=cfg_path,
            plugin_name=plugin_name,
            repo_dir_name=repo_dir_name,
            parent_dir_posix=parent_posix,
            is_worktree=worktree,
        )

    try:
        data = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError) as exc:
        return RegistrationStatus(
            state="invalid_json",
            plugins_json_path=cfg_path,
            plugin_name=plugin_name,
            repo_dir_name=repo_dir_name,
            parent_dir_posix=parent_posix,
            is_worktree=worktree,
            error=str(exc),
        )

    if not isinstance(data, dict):
        return RegistrationStatus(
            state="invalid_json",
            plugins_json_path=cfg_path,
            plugin_name=plugin_name,
            repo_dir_name=repo_dir_name,
            parent_dir_posix=parent_posix,
            is_worktree=worktree,
            error="Top-level JSON value must be an object.",
        )

    entries = data.get("entries", [])
    if not isinstance(entries, list):
        return RegistrationStatus(
            state="invalid_json",
            plugins_json_path=cfg_path,
            plugin_name=plugin_name,
            repo_dir_name=repo_dir_name,
            parent_dir_posix=parent_posix,
            is_worktree=worktree,
            error="'entries' field must be a JSON array.",
        )

    matched_current = is_auto_discovered
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        entry_path = entry.get("path")
        if not isinstance(entry_path, str) or not entry_path.strip():
            continue
        entry_norm = _normalize_path_for_compare(entry_path, plat)
        entry_dir = Path(os.path.expanduser(entry_path.strip()))
        include_only = entry.get("include_only")
        covers_current_name = include_only is None or (
            isinstance(include_only, list)
            and any(isinstance(item, str) and _same_dir_name(item, repo_dir_name, plat) for item in include_only)
        )
        if entry_norm == target_parent_norm and covers_current_name:
            matched_current = True
            # Still inspect sibling entries in `include_only` on the same parent for duplicate clones.
            if isinstance(include_only, list):
                for item in include_only:
                    if (
                        isinstance(item, str)
                        and not _same_dir_name(item, repo_dir_name, plat)
                        and _entry_child_claims_plugin(entry_dir, item, plugin_name, plat)
                    ):
                        other_matches.append(f"{entry_path} ({item})")
            continue

        # Detect another path registering the same plugin name / folder name
        if isinstance(include_only, list):
            if any(
                isinstance(item, str)
                and (
                    _same_dir_name(item, repo_dir_name, plat)
                    or _entry_child_claims_plugin(entry_dir, item, plugin_name, plat)
                )
                for item in include_only
            ):
                other_matches.append(entry_path)
        elif include_only is None and _wildcard_entry_claims_plugin(entry_dir, plugin_name, plat):
            other_matches.append(entry_path)

    dedup_others = tuple(dict.fromkeys(other_matches))

    if matched_current and dedup_others:
        return RegistrationStatus(
            state="duplicate_registration",
            plugins_json_path=cfg_path,
            plugin_name=plugin_name,
            repo_dir_name=repo_dir_name,
            parent_dir_posix=parent_posix,
            is_worktree=worktree,
            other_path=dedup_others[0],
            other_paths=dedup_others,
        )

    if is_auto_discovered:
        return RegistrationStatus(
            state="auto_discovered",
            plugins_json_path=cfg_path,
            plugin_name=plugin_name,
            repo_dir_name=repo_dir_name,
            parent_dir_posix=parent_posix,
            is_worktree=worktree,
        )

    if matched_current:
        return RegistrationStatus(
            state="registered",
            plugins_json_path=cfg_path,
            plugin_name=plugin_name,
            repo_dir_name=repo_dir_name,
            parent_dir_posix=parent_posix,
            is_worktree=worktree,
        )

    if dedup_others:
        return RegistrationStatus(
            state="registered_elsewhere",
            plugins_json_path=cfg_path,
            plugin_name=plugin_name,
            repo_dir_name=repo_dir_name,
            parent_dir_posix=parent_posix,
            is_worktree=worktree,
            other_path=dedup_others[0],
            other_paths=dedup_others,
        )

    return RegistrationStatus(
        state="not_registered",
        plugins_json_path=cfg_path,
        plugin_name=plugin_name,
        repo_dir_name=repo_dir_name,
        parent_dir_posix=parent_posix,
        is_worktree=worktree,
    )


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        rendered = json.dumps(payload, indent=2) + "\n"
        fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
                handle.write(rendered)
            os.replace(tmp_path, path)
        except BaseException:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise
    except OSError as exc:
        raise RebuildError(f"Failed to write '{path}': {exc}") from exc


def register_plugin(
    repo_root: Path,
    *,
    dry_run: bool,
    force_register: bool = False,
    platform_name: str | None = None,
    plugins_json_path: Path | None = None,
    auto_plugins_dir: Path | None = None,
) -> RegistrationStatus:
    """Safely register repo_root in ~/.gemini/config/plugins.json (preserving all existing entries)."""
    plat = platform_name or detect_platform()
    status = check_plugin_registration(
        repo_root,
        platform_name=plat,
        plugins_json_path=plugins_json_path,
        auto_plugins_dir=auto_plugins_dir,
    )

    if status.is_worktree and not force_register:
        raise RebuildError(
            "Refusing to register a temporary git worktree in global ~/.gemini/config/plugins.json.\n"
            "Run `python rebuild.py --register` from your main checkout instead "
            "(or pass --force-register if you intentionally want to register this worktree)."
        )

    if status.state in ("auto_discovered", "registered"):
        return status

    if status.state == "invalid_json":
        raise RebuildError(
            f"Cannot update '{status.plugins_json_path}' because it is not valid JSON: {status.error}\n"
            "Fix the file manually and add this entry to preserve your existing configuration:\n"
            f'  {{"path": "{status.parent_dir_posix}", "include_only": ["{status.repo_dir_name}"]}}'
        )

    if status.state in ("registered_elsewhere", "duplicate_registration") and not force_register:
        others_list = ", ".join(status.other_paths or ((status.other_path,) if status.other_path else ()))
        raise RebuildError(
            f"'{status.plugin_name}' is already registered under another path ({others_list}) "
            f"in '{status.plugins_json_path}'.\n"
            "Registering two checkouts of the same plugin causes silent name collisions in Antigravity.\n"
            "Re-run with --register --force-register to clean up conflicting entries and use this checkout."
        )

    cfg_path = status.plugins_json_path
    if cfg_path.is_file():
        data: dict[str, Any] = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
        entries = list(data.get("entries", []))
    else:
        data = {}
        entries = []

    target_parent_norm = _normalize_path_for_compare(status.parent_dir_posix, plat)
    auto_dir = (auto_plugins_dir if auto_plugins_dir is not None else default_auto_plugins_dir()).resolve()
    is_auto_dir = target_parent_norm == _normalize_path_for_compare(auto_dir, plat)

    if force_register and status.state in ("registered_elsewhere", "duplicate_registration"):
        cleaned_entries: list[Any] = []
        for entry in entries:
            if not isinstance(entry, dict):
                cleaned_entries.append(entry)
                continue
            entry_path = entry.get("path")
            entry_norm = (
                _normalize_path_for_compare(entry_path, plat) if isinstance(entry_path, str) else ""
            )
            entry_dir = Path(os.path.expanduser(entry_path.strip())) if isinstance(entry_path, str) else Path()
            include_only = entry.get("include_only")
            if isinstance(include_only, list):
                remaining = []
                for item in include_only:
                    is_current_exact = (
                        entry_norm == target_parent_norm
                        and isinstance(item, str)
                        and _same_dir_name(item, status.repo_dir_name, plat)
                    )
                    is_conflict = (
                        not is_current_exact
                        and isinstance(item, str)
                        and (
                            _same_dir_name(item, status.repo_dir_name, plat)
                            or _entry_child_claims_plugin(entry_dir, item, status.plugin_name, plat)
                        )
                    )
                    if not is_conflict:
                        remaining.append(item)
                if len(remaining) != len(include_only):
                    if remaining:
                        updated = dict(entry)
                        updated["include_only"] = remaining
                        cleaned_entries.append(updated)
                    continue
            cleaned_entries.append(entry)
        entries = cleaned_entries

    if not is_auto_dir:
        merged_into_existing = False
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            entry_path = entry.get("path")
            if not isinstance(entry_path, str):
                continue
            if _normalize_path_for_compare(entry_path, plat) == target_parent_norm:
                include_only = entry.get("include_only")
                if include_only is None:
                    merged_into_existing = True
                    break
                if isinstance(include_only, list):
                    if not any(
                        isinstance(item, str) and _same_dir_name(item, status.repo_dir_name, plat)
                        for item in include_only
                    ):
                        include_only.append(status.repo_dir_name)
                    merged_into_existing = True
                    break

        if not merged_into_existing:
            entries.append(
                {
                    "path": status.parent_dir_posix,
                    "include_only": [status.repo_dir_name],
                }
            )

    data["entries"] = entries

    if dry_run:
        print(f"  [dry-run] write Antigravity plugin entry into {cfg_path}")
        return RegistrationStatus(
            state="would_register",
            plugins_json_path=cfg_path,
            plugin_name=status.plugin_name,
            repo_dir_name=status.repo_dir_name,
            parent_dir_posix=status.parent_dir_posix,
            is_worktree=status.is_worktree,
        )

    _atomic_write_json(cfg_path, data)
    return check_plugin_registration(
        repo_root,
        platform_name=plat,
        plugins_json_path=cfg_path,
        auto_plugins_dir=auto_plugins_dir,
    )


def run_git_pull(
    repo_root: Path,
    toolchain: ToolchainInfo,
    *,
    dry_run: bool,
    runner: CommandRunner = default_command_runner,
) -> bool:
    """Run `git pull --ff-only` safely; returns True if `rebuild.py` itself changed on disk."""
    git_path = _require_tool_path(toolchain.git_path, "git")
    if dry_run:
        print(f"  [dry-run] {_format_cmd([git_path, 'pull', '--ff-only'])}")
        return False

    probe = runner([git_path, "rev-parse", "--show-toplevel"], repo_root, None, True, False, None)
    if probe.returncode != 0 or not probe.stdout.strip():
        raise RebuildError(f"'{repo_root}' is not a git working tree; cannot run --pull.", exit_code=2)

    toplevel = Path(probe.stdout.strip().splitlines()[-1]).resolve()
    if _normalize_path_for_compare(toplevel, toolchain.platform_name) != _normalize_path_for_compare(
        repo_root.resolve(), toolchain.platform_name
    ):
        raise RebuildError(
            f"'{repo_root}' is not the root of a git repository (git top-level is '{toplevel}'); "
            "refusing to run --pull against an unrelated parent repository.",
            exit_code=2,
        )

    script_path = repo_root / "rebuild.py"
    before_hash = hashlib.sha256(script_path.read_bytes()).hexdigest() if script_path.is_file() else None

    pull_res = runner([git_path, "pull", "--ff-only"], repo_root, None, False, False, None)
    if pull_res.returncode != 0:
        raise RebuildError(
            "`git pull --ff-only` failed. Resolve any uncommitted changes or branch divergence, then re-run `python rebuild.py`."
        )

    after_hash = hashlib.sha256(script_path.read_bytes()).hexdigest() if script_path.is_file() else None
    return before_hash is not None and after_hash is not None and before_hash != after_hash


def run_tests(
    repo_root: Path,
    toolchain: ToolchainInfo,
    *,
    include_server: bool,
    include_ui: bool,
    dry_run: bool,
    runner: CommandRunner = default_command_runner,
) -> list[str]:
    """Run offline Python pytest and UI vitest suites."""
    ran: list[str] = []
    if include_server:
        uv_path = _require_tool_path(toolchain.uv_path, "uv")
        py_cmd = [uv_path, "run", "--no-sync", "--directory", str(repo_root / "server"), "pytest", "-v"]
        if dry_run:
            print(f"  [dry-run] {_format_cmd(py_cmd)}")
        else:
            res = runner(py_cmd, repo_root, None, False, False, None)
            if res.returncode != 0:
                raise RebuildError(f"Python test suite (`pytest`) failed with exit code {res.returncode}.")
        ran.append("Python pytest suite")

    if include_ui:
        npm_path = _require_tool_path(toolchain.npm_path, "npm")
        ui_dir = repo_root / "ui"
        ui_cmd = [npm_path, "run", "test", "--", "--run"]
        if dry_run:
            print(f"  [dry-run] (in ui/) {_format_cmd(ui_cmd)}")
        else:
            res = runner(ui_cmd, ui_dir, None, False, False, None)
            if res.returncode != 0:
                raise RebuildError(f"UI unit test suite (`vitest`) failed with exit code {res.returncode}.")
        ran.append("UI vitest suite")

    return ran


def install_playwright_browsers(
    repo_root: Path,
    toolchain: ToolchainInfo,
    *,
    dry_run: bool,
    runner: CommandRunner = default_command_runner,
) -> None:
    npx_path = _require_tool_path(toolchain.npx_path, "npx")
    ui_dir = repo_root / "ui"
    cmd = [npx_path, "playwright", "install", "chromium"]
    if dry_run:
        print(f"  [dry-run] (in ui/) {_format_cmd(cmd)}")
        return
    res = runner(cmd, ui_dir, None, False, False, None)
    if res.returncode != 0:
        raise RebuildError(f"`npx playwright install chromium` failed with exit code {res.returncode}.")


def run_e2e_tests(
    repo_root: Path,
    toolchain: ToolchainInfo,
    *,
    dry_run: bool,
    runner: CommandRunner = default_command_runner,
) -> None:
    npm_path = _require_tool_path(toolchain.npm_path, "npm")
    ui_dir = repo_root / "ui"
    # Invoke local playwright directly (--no prevents npm registry downloads) since rebuild.py already built the bundle.
    # Pass UV_NO_SYNC=1 so playwright.config.ts's harness webServer reuses the freshly synced venv
    # without hitting Windows .exe locks when Antigravity is open.
    cmd = [npm_path, "exec", "--no", "--", "playwright", "test"]
    if dry_run:
        print(f"  [dry-run] (in ui/) UV_NO_SYNC=1 {_format_cmd(cmd)}")
        return
    res = runner(cmd, ui_dir, {"UV_NO_SYNC": "1"}, False, False, None)
    if res.returncode != 0:
        raise RebuildError(
            f"Playwright E2E suite failed with exit code {res.returncode}.\n"
            "Tip: On a fresh machine, run `python rebuild.py --install-browsers --e2e` to install Chromium first."
        )


GITHUB_REPO_OWNER = "karlhiramoto"
GITHUB_REPO_NAME = "financial-planner"
RELEASE_DOWNLOAD_HOSTS: frozenset[str] = frozenset(
    {"github.com", "objects.githubusercontent.com", "release-assets.githubusercontent.com"}
)
SHA256_LINE_RE = re.compile(r"^([0-9a-fA-F]{64})\s+\*?(.+)$")
RELEASE_SEMVER_RE = re.compile(r"^v?(\d+\.\d+\.\d+)$")
RELEASE_URL_CONTROL_RE = re.compile(r"[\x00-\x20\x7f\\]")


class _PinnedReleaseRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> urllib.request.Request | None:
        resolved = urllib.parse.urljoin(req.full_url, newurl)
        _validate_release_url(resolved)
        return super().redirect_request(req, fp, code, msg, headers, resolved)


def _validate_release_url(url: str) -> str:
    cleaned = url.strip()
    if not cleaned or RELEASE_URL_CONTROL_RE.search(cleaned):
        raise RebuildError("Refusing malformed release URL containing whitespace, control characters, or backslashes.")
    parsed = urllib.parse.urlsplit(cleaned)
    if parsed.scheme.lower() != "https":
        raise RebuildError(f"Refusing non-HTTPS release URL: {cleaned!r}")
    if "@" in parsed.netloc or parsed.username or parsed.password:
        raise RebuildError("Refusing release URL containing embedded credentials.")
    try:
        port = parsed.port
    except ValueError as exc:
        raise RebuildError("Refusing release URL with invalid port.") from exc
    if port not in (None, 443):
        raise RebuildError(f"Refusing non-standard HTTPS port {port}.")
    host = (parsed.hostname or "").lower()
    if host not in RELEASE_DOWNLOAD_HOSTS:
        raise RebuildError(f"Refusing untrusted release download host: {host!r}")
    for candidate in (parsed.path, urllib.parse.unquote(parsed.path)):
        if "\\" in candidate or "\x00" in candidate or any(seg in {".", ".."} for seg in candidate.split("/")):
            raise RebuildError("Refusing release URL containing path traversal segments.")
    if host == "github.com":
        prefix = f"/{GITHUB_REPO_OWNER}/{GITHUB_REPO_NAME}/releases/download/"
        if not parsed.path.startswith(prefix):
            raise RebuildError(f"Refusing GitHub URL outside {prefix!r}: {parsed.path!r}")
    return cleaned


def _download_release_bytes(url: str, *, max_bytes: int) -> bytes:
    safe_url = _validate_release_url(url)
    req = urllib.request.Request(  # noqa: S310  # scheme & host strictly pinned by _validate_release_url
        safe_url,
        headers={"User-Agent": "financial-planner-rebuild/1.0"},
        method="GET",
    )
    opener = urllib.request.build_opener(_PinnedReleaseRedirectHandler())
    try:
        with opener.open(req, timeout=20) as resp:  # noqa: S310
            chunks: list[bytes] = []
            total = 0
            while True:
                chunk = resp.read(65536)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    raise RebuildError(f"Release download exceeded {max_bytes} byte limit: {safe_url}")
                chunks.append(chunk)
            return b"".join(chunks)
    except urllib.error.HTTPError as exc:
        raise RebuildError(
            f"Could not download '{safe_url}' (HTTP {exc.code}). "
            "If this version has not been published to GitHub Releases yet, build locally with Node.js 22+."
        ) from exc
    except (urllib.error.URLError, http.client.HTTPException, OSError) as exc:
        raise RebuildError(f"Network error downloading '{safe_url}': {exc}") from exc


def fetch_prebuilt_ui_bundle(
    repo_root: Path,
    *,
    dry_run: bool,
    fetch_bytes: Callable[[str, int], bytes] | None = None,
) -> Path:
    """Download SHA-256-verified, CSP-checked prebuilt dashboard-vX.Y.Z.html from GitHub Releases."""
    manifest = json.loads((repo_root / "plugin.json").read_text(encoding="utf-8"))
    version_raw = str(manifest.get("version") or "").strip()
    ver_match = RELEASE_SEMVER_RE.match(version_raw)
    if not ver_match:
        raise RebuildError(
            f"plugin.json version {version_raw!r} is not valid semver (MAJOR.MINOR.PATCH) for --fetch-ui."
        )
    tag = f"v{ver_match.group(1)}"
    asset_name = f"dashboard-{tag}.html"
    base_url = f"https://github.com/{GITHUB_REPO_OWNER}/{GITHUB_REPO_NAME}/releases/download/{tag}"
    sums_url = f"{base_url}/SHA256SUMS.txt"
    asset_url = f"{base_url}/{asset_name}"
    target = repo_root / UI_BUNDLE_REL

    if dry_run:
        print(f"  [dry-run] download {sums_url}")
        print(f"  [dry-run] download & verify {asset_url} -> {UI_BUNDLE_REL.as_posix()}")
        return target

    downloader = fetch_bytes or (lambda u, cap: _download_release_bytes(u, max_bytes=cap))
    try:
        sums_text = downloader(sums_url, 256 * 1024).decode("utf-8", errors="strict")
    except UnicodeDecodeError as exc:
        raise RebuildError(f"SHA256SUMS.txt for {tag} is not valid UTF-8.") from exc

    expected_sha: str | None = None
    for raw_line in sums_text.splitlines():
        m = SHA256_LINE_RE.match(raw_line.strip())
        if not m:
            continue
        raw_name = m.group(2).strip()
        if raw_name.startswith("./"):
            raw_name = raw_name[2:]
        if raw_name != asset_name:
            continue
        digest = m.group(1).lower()
        if expected_sha is not None and expected_sha != digest:
            raise RebuildError(f"SHA256SUMS.txt for {tag} contains conflicting checksums for '{asset_name}'.")
        expected_sha = digest
    if not expected_sha:
        raise RebuildError(f"SHA256SUMS.txt for {tag} does not list '{asset_name}'.")

    html_bytes = downloader(asset_url, UI_BUNDLE_HARD_LIMIT_BYTES)
    if not html_bytes or len(html_bytes) >= UI_BUNDLE_HARD_LIMIT_BYTES:
        raise RebuildError(f"Downloaded '{asset_name}' is empty or exceeds Antigravity's 10 MiB hard limit.")
    actual_sha = hashlib.sha256(html_bytes).hexdigest()
    if not hmac.compare_digest(actual_sha, expected_sha):
        raise RebuildError(
            f"SHA-256 mismatch for '{asset_name}': expected {expected_sha}, got {actual_sha}."
        )

    # Verify UTF-8 + single-file CSP BEFORE writing/replacing target on disk.
    try:
        html_text = html_bytes.decode("utf-8", errors="strict")
    except UnicodeDecodeError as exc:
        raise RebuildError(f"Downloaded '{asset_name}' is not valid UTF-8.") from exc
    csp_parser = _BundleCspHtmlParser()
    csp_parser.feed(html_text)
    csp_parser.close()
    if csp_parser.violations:
        raise RebuildError(
            f"Downloaded '{asset_name}' failed CSP single-file check: {'; '.join(csp_parser.violations)}"
        )

    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.parent / f".{target.name}.{os.getpid()}.{threading.get_ident()}.tmp"
    tmp.write_bytes(html_bytes)
    try:
        for attempt in range(4):
            try:
                tmp.replace(target)
                break
            except PermissionError:
                if attempt == 3:
                    raise
                time.sleep(0.05 * (attempt + 1))
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass
    return target


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="rebuild.py",
        allow_abbrev=False,
        description=(
            "Cross-platform setup and rebuild tool for the Financial Planner Antigravity plugin "
            "(Windows, macOS, Linux). Safe to run for a brand-new clone or after `git pull`."
        ),
    )
    parser.add_argument(
        "--pull",
        action="store_true",
        help="Run `git pull --ff-only` before rebuilding (re-executes if rebuild.py itself updates).",
    )
    parser.add_argument(
        "--clean",
        action="store_true",
        help="Remove local build artifacts (.venv, node_modules, dist, ui_dist) before rebuilding. Never touches personal ${PLUGIN_DATA}.",
    )
    parser.add_argument(
        "--force-npm",
        action="store_true",
        help="Always run `npm ci --include=dev` even when ui/package-lock.json has not changed.",
    )
    parser.add_argument(
        "--fetch-ui",
        action="store_true",
        help="Download SHA-256-verified prebuilt dashboard.html from GitHub Releases instead of building with Node.js.",
    )
    parser.add_argument(
        "--no-dev",
        action="store_true",
        help="Sync only runtime Python dependencies (`uv sync` without `--extra dev`).",
    )

    scope_group = parser.add_mutually_exclusive_group()
    scope_group.add_argument(
        "--server-only",
        action="store_true",
        help="Only sync and smoke-check the Python MCP server (`server/`).",
    )
    scope_group.add_argument(
        "--ui-only",
        action="store_true",
        help="Only install dependencies, build, and verify the React MCP App bundle (`ui/`).",
    )

    parser.add_argument(
        "--test",
        action="store_true",
        help="Run offline automated test suites (`pytest` and `vitest`) after rebuilding.",
    )
    parser.add_argument(
        "--install-browsers",
        action="store_true",
        help="Install Playwright Chromium (`npx playwright install chromium`) for E2E verification.",
    )
    parser.add_argument(
        "--e2e",
        action="store_true",
        help="Run the Playwright Chromium all-tabs E2E test suite after rebuilding.",
    )
    parser.add_argument(
        "--register",
        action="store_true",
        help="Safely register this checkout in `~/.gemini/config/plugins.json` (preserves existing entries).",
    )
    parser.add_argument(
        "--force-register",
        action="store_true",
        help="Used with --register to switch registration from another checkout path or allow registering a worktree.",
    )
    parser.add_argument(
        "--check-only",
        action="store_true",
        help="Read-only preflight check of toolchains, built bundle, and Antigravity plugin registration.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print every step and command that would run without modifying files or executing builds.",
    )
    return parser


def validate_args(args: argparse.Namespace) -> None:
    if args.force_register and not args.register:
        raise RebuildError("--force-register must be combined with --register.", exit_code=2)

    if args.check_only:
        incompatible = [
            flag
            for flag, enabled in (
                ("--pull", args.pull),
                ("--clean", args.clean),
                ("--force-npm", args.force_npm),
                ("--fetch-ui", getattr(args, "fetch_ui", False)),
                ("--test", args.test),
                ("--install-browsers", args.install_browsers),
                ("--e2e", args.e2e),
                ("--register", args.register),
            )
            if enabled
        ]
        if incompatible:
            raise RebuildError(
                f"--check-only is strictly read-only and cannot be combined with: {', '.join(incompatible)}.",
                exit_code=2,
            )

    if args.no_dev and args.test and not args.ui_only:
        raise RebuildError(
            "--no-dev cannot be combined with --test unless --ui-only is set (pytest is a dev extra).",
            exit_code=2,
        )
    if args.no_dev and args.e2e:
        raise RebuildError(
            "--no-dev cannot be combined with --e2e (financial-planner-harness requires dev dependencies).",
            exit_code=2,
        )
    if args.server_only and args.e2e:
        raise RebuildError("--server-only cannot be combined with --e2e.", exit_code=2)
    if args.ui_only and args.e2e:
        raise RebuildError("--ui-only cannot be combined with --e2e (E2E requires both server and UI).", exit_code=2)
    if args.server_only and args.install_browsers:
        raise RebuildError("--server-only cannot be combined with --install-browsers.", exit_code=2)
    if getattr(args, "fetch_ui", False) and args.server_only:
        raise RebuildError("--fetch-ui cannot be combined with --server-only.", exit_code=2)
    if getattr(args, "fetch_ui", False) and args.force_npm:
        raise RebuildError("--fetch-ui cannot be combined with --force-npm.", exit_code=2)
    if getattr(args, "fetch_ui", False) and (args.test or args.e2e or args.install_browsers):
        raise RebuildError(
            "--fetch-ui skips Node.js/npm dependency installation and cannot be combined with "
            "--test, --e2e, or --install-browsers (omit --fetch-ui to build and run UI/E2E tests).",
            exit_code=2,
        )


def _reconstruct_reexec_argv(args: argparse.Namespace) -> list[str]:
    """Reconstruct CLI flags from parsed args excluding `--pull` for safe self-re-exec."""
    flag_map = (
        ("clean", "--clean"),
        ("force_npm", "--force-npm"),
        ("fetch_ui", "--fetch-ui"),
        ("no_dev", "--no-dev"),
        ("server_only", "--server-only"),
        ("ui_only", "--ui-only"),
        ("test", "--test"),
        ("install_browsers", "--install-browsers"),
        ("e2e", "--e2e"),
        ("register", "--register"),
        ("force_register", "--force-register"),
        ("check_only", "--check-only"),
        ("dry_run", "--dry-run"),
    )
    return [flag for attr, flag in flag_map if getattr(args, attr, False)]


def _print_registration_summary(reg: RegistrationStatus) -> None:
    snippet = json.dumps(
        {"entries": [{"path": reg.parent_dir_posix, "include_only": [reg.repo_dir_name]}]},
        indent=2,
    )
    if reg.state == "auto_discovered":
        print(f"  Antigravity plugin: auto-discovered inside {reg.parent_dir_posix}")
    elif reg.state == "registered":
        print(f"  Antigravity plugin: registered in {reg.plugins_json_path}")
    elif reg.state == "would_register":
        print(f"  Antigravity plugin: [dry-run] would register in {reg.plugins_json_path}")
    elif reg.state == "duplicate_registration":
        others = ", ".join(reg.other_paths or ((reg.other_path,) if reg.other_path else ()))
        print(
            f"  Antigravity plugin: COLLISION -- registered here AND at ({others}) in {reg.plugins_json_path}"
        )
        if not reg.is_worktree:
            print(
                "    To remove conflicting `include_only` entries: python rebuild.py --register --force-register "
                "(remove/relocate any duplicate copy inside ~/.gemini/config/plugins/ or wildcard directory manually)"
            )
    elif reg.state == "registered_elsewhere":
        others = ", ".join(reg.other_paths or ((reg.other_path,) if reg.other_path else ()))
        print(
            f"  Antigravity plugin: registered at a DIFFERENT path ({others}) in {reg.plugins_json_path}"
        )
        if not reg.is_worktree:
            print("    To switch to this checkout: python rebuild.py --register --force-register")
    elif reg.state == "invalid_json":
        print(f"  Antigravity plugin: could not parse {reg.plugins_json_path} ({reg.error})")
        print("    Add this entry manually:")
        for line in snippet.splitlines():
            print(f"      {line}")
    else:
        print(f"  Antigravity plugin: NOT registered yet ({reg.plugins_json_path})")
        if reg.is_worktree:
            print("    (This checkout is a git worktree -- register your main checkout instead.)")
        else:
            print("    Run `python rebuild.py --register` or add to ~/.gemini/config/plugins.json:")
            for line in snippet.splitlines():
                print(f"      {line}")


def run_rebuild(
    args: argparse.Namespace,
    *,
    repo_root: Path | None = None,
    raw_argv: Sequence[str] | None = None,
    platform_name: str | None = None,
    which: WhichFunc = shutil.which,
    runner: CommandRunner = default_command_runner,
    plugins_json_path: Path | None = None,
    auto_plugins_dir: Path | None = None,
    machine: str | None = None,
) -> RebuildReport:
    started = time.monotonic()
    root = (repo_root if repo_root is not None else Path(__file__).resolve().parent).resolve()
    validate_args(args)
    validate_repo_root(root)

    include_server = not args.ui_only
    include_ui = not args.server_only
    fetch_ui = bool(getattr(args, "fetch_ui", False))
    need_node_ui = include_ui and (not fetch_ui or args.test or args.e2e)
    include_dev = not args.no_dev
    report = RebuildReport()

    print("==> Financial Planner Rebuild")
    print(f"    Platform : {platform_name or detect_platform()} ({machine or platform.machine() or 'unknown'})")
    print(f"    Repo root: {root}")

    # Step 1: Preflight toolchain check
    print("\n[STEP] Checking prerequisites...")
    toolchain, tc_errors, tc_warnings = check_toolchains(
        root,
        need_server=include_server,
        need_ui=need_node_ui,
        need_git=args.pull,
        need_npx=args.install_browsers,
        platform_name=platform_name,
        which=which,
        runner=runner,
    )
    report.warnings.extend(tc_warnings)

    py_str = f"{toolchain.python_version[0]}.{toolchain.python_version[1]}.{toolchain.python_version[2]}"
    print(f"  Python : {py_str} ({toolchain.python_executable})")
    if include_server:
        print(f"  uv     : {toolchain.uv_version or 'MISSING'}")
    if need_node_ui:
        print(f"  Node.js: {toolchain.node_version or 'MISSING'}")
        print(f"  npm    : {toolchain.npm_version or 'MISSING'}")
    elif include_ui and fetch_ui:
        print("  UI mode: --fetch-ui (prebuilt GitHub Release bundle; Node.js not required)")
    if args.install_browsers:
        print(f"  npx    : {toolchain.npx_version or 'MISSING'}")
    if args.pull:
        print(f"  git    : {toolchain.git_version or 'MISSING'}")

    for warn in tc_warnings:
        print(f"  [WARN] {warn}")

    if tc_errors:
        joined = "\n".join(f"  - {err}" for err in tc_errors)
        raise RebuildError(f"Missing or incompatible prerequisites:\n{joined}", exit_code=2)
    report.steps_completed.append("Prerequisite toolchain check")

    if args.check_only:
        print("\n[STEP] Inspecting build artifacts & Antigravity registration...")
        check_defects: list[str] = []
        if include_ui:
            report.bundle_check = verify_ui_bundle(root)
            report.warnings.extend(report.bundle_check.warnings)
            if report.bundle_check.ok:
                print(
                    f"  [OK] UI bundle: {UI_BUNDLE_REL.as_posix()} "
                    f"({report.bundle_check.size_bytes / 1024:.1f} KiB, single-file CSP clean)"
                )
                for warn in report.bundle_check.warnings:
                    print(f"  [WARN] {warn}")
            elif not report.bundle_check.exists:
                print(f"  [NOT BUILT] {UI_BUNDLE_REL.as_posix()} (run `python rebuild.py` to build)")
            else:
                for err in report.bundle_check.errors:
                    print(f"  [FAIL] {err}")
                    check_defects.append(err)
        if include_server:
            venv_dir = root / "server" / ".venv"
            print(
                f"  Server dev/test venv: {'present' if venv_dir.is_dir() else 'not created yet'} "
                "(server/.venv; Antigravity runtime uses UV_PROJECT_ENVIRONMENT=${PLUGIN_DATA}/venv)"
            )
        report.registration = check_plugin_registration(
            root,
            platform_name=toolchain.platform_name,
            plugins_json_path=plugins_json_path,
            auto_plugins_dir=auto_plugins_dir,
        )
        _print_registration_summary(report.registration)
        if report.registration.state == "invalid_json":
            check_defects.append(
                f"Invalid JSON in {report.registration.plugins_json_path}: {report.registration.error}"
            )
        elif report.registration.state == "duplicate_registration":
            check_defects.append(
                f"Duplicate Antigravity registration collision for '{report.registration.plugin_name}'."
            )
        if check_defects:
            joined = "\n".join(f"  - {item}" for item in check_defects)
            raise RebuildError(f"Preflight inspection found hard defects:\n{joined}", exit_code=1)
        return report

    # Step 2: Optional git pull --ff-only
    if args.pull:
        print("\n[STEP] Pulling latest changes (`git pull --ff-only`)...")
        script_updated = run_git_pull(root, toolchain, dry_run=args.dry_run, runner=runner)
        report.steps_completed.append("git pull --ff-only")
        if script_updated and not args.dry_run and os.environ.get(REEXEC_GUARD_ENV) != "1":
            print("[INFO] rebuild.py was updated by `git pull`; re-running updated script...")
            reexec_args = (
                [arg for arg in raw_argv if arg != "--pull"]
                if raw_argv is not None
                else _reconstruct_reexec_argv(args)
            )
            reexec_res = runner(
                [sys.executable, str(root / "rebuild.py"), *reexec_args],
                root,
                {REEXEC_GUARD_ENV: "1"},
                False,
                False,
                None,
            )
            if reexec_res.returncode != 0:
                raise RebuildError(
                    f"Updated rebuild.py exited with code {reexec_res.returncode}.",
                    exit_code=reexec_res.returncode,
                )
            report.steps_completed.append("Delegated rebuild to updated rebuild.py")
            return report

    # Step 3: Optional --clean
    if args.clean:
        print("\n[STEP] Cleaning local build artifacts (personal ${PLUGIN_DATA} untouched)...")
        removed = clean_build_artifacts(
            root,
            include_server=include_server,
            include_ui=include_ui,
            dry_run=args.dry_run,
        )
        if removed:
            print(f"  Removed: {', '.join(removed)}")
            report.steps_completed.append(f"Cleaned ({len(removed)} paths)")
        else:
            print("  Nothing to clean.")
            report.steps_skipped.append("Clean (already clean)")

    # Step 4: Python server sync
    if include_server:
        mode_label = "with dev extras" if include_dev else "runtime only"
        print(f"\n[STEP] Syncing Python MCP server (`server/`, {mode_label})...")
        sync_warnings = sync_python_server(
            root,
            toolchain,
            include_dev=include_dev,
            dry_run=args.dry_run,
            runner=runner,
        )
        report.warnings.extend(sync_warnings)
        report.steps_completed.append(f"Python server sync ({mode_label})")
    else:
        report.steps_skipped.append("Python server sync (--ui-only)")

    # Step 5: UI npm install + single-file Vite build (or SHA-256-verified release fetch)
    if include_ui and fetch_ui:
        print("\n[STEP] Fetching SHA-256-verified prebuilt UI bundle from GitHub Releases...")
        fetch_prebuilt_ui_bundle(root, dry_run=args.dry_run)
        report.steps_completed.append("UI prebuilt release fetch")
        if not args.dry_run:
            bundle = verify_ui_bundle(root)
            report.bundle_check = bundle
            report.warnings.extend(bundle.warnings)
            if not bundle.ok:
                joined = "\n".join(f"  - {err}" for err in bundle.errors)
                raise RebuildError(f"Fetched UI bundle verification failed:\n{joined}")
            print(
                f"  [OK] Verified {UI_BUNDLE_REL.as_posix()} "
                f"({bundle.size_bytes / 1024:.1f} KiB, zero non-inlined CSP tags)"
            )
    elif include_ui:
        print("\n[STEP] Checking UI dependencies (`ui/`)...")
        installed, reason = install_ui_dependencies(
            root,
            toolchain,
            force_npm=args.force_npm or args.clean,
            dry_run=args.dry_run,
            runner=runner,
            machine=machine,
        )
        if installed:
            if args.dry_run:
                print(f"  [dry-run] Would install UI dependencies ({reason}).")
            else:
                print(f"  [OK] Installed UI dependencies ({reason}).")
            report.steps_completed.append("UI npm install")
        else:
            print(f"  [SKIP] UI dependencies up to date ({reason}); pass --force-npm to reinstall.")
            report.steps_skipped.append("UI npm install (lockfile unchanged)")

        print("\n[STEP] Building single-file MCP App dashboard (`ui/` -> `ui_dist/dashboard.html`)...")
        build_ui_bundle(root, toolchain, dry_run=args.dry_run, runner=runner)
        report.steps_completed.append("UI single-file build")

        if not args.dry_run:
            bundle = verify_ui_bundle(root)
            report.bundle_check = bundle
            report.warnings.extend(bundle.warnings)
            if not bundle.ok:
                joined = "\n".join(f"  - {err}" for err in bundle.errors)
                raise RebuildError(f"Built UI bundle verification failed:\n{joined}")
            print(
                f"  [OK] Verified {UI_BUNDLE_REL.as_posix()} "
                f"({bundle.size_bytes / 1024:.1f} KiB, zero non-inlined CSP tags)"
            )
            for warn in bundle.warnings:
                print(f"  [WARN] {warn}")
    else:
        report.steps_skipped.append("UI install & build (--server-only)")

    # Step 6: Fast offline smoke verification
    if include_server:
        print("\n[STEP] Running offline MCP server & safety hook smoke check...")
        verify_server_smoke(root, toolchain, dry_run=args.dry_run, runner=runner)
        if not args.dry_run:
            print("  [OK] MCP CLI entrypoint and PreToolUse safety hook verified.")
        report.steps_completed.append("Server & hook smoke check")

    # Step 7: Optional Playwright Chromium install
    if args.install_browsers:
        print("\n[STEP] Installing Playwright Chromium browser...")
        install_playwright_browsers(root, toolchain, dry_run=args.dry_run, runner=runner)
        report.steps_completed.append("Playwright Chromium install")

    # Step 8: Optional offline test suites
    if args.test:
        print("\n[STEP] Running offline test suites...")
        ran_suites = run_tests(
            root,
            toolchain,
            include_server=include_server,
            include_ui=include_ui,
            dry_run=args.dry_run,
            runner=runner,
        )
        report.steps_completed.extend(ran_suites)

    # Step 9: Optional Playwright E2E suite
    if args.e2e:
        print("\n[STEP] Running Playwright Chromium all-tabs E2E suite...")
        run_e2e_tests(root, toolchain, dry_run=args.dry_run, runner=runner)
        report.steps_completed.append("Playwright all-tabs E2E suite")

    # Step 10: Antigravity plugin registration (opt-in write, read-only status otherwise)
    if args.register:
        print("\n[STEP] Registering plugin in Antigravity (`~/.gemini/config/plugins.json`)...")
        report.registration = register_plugin(
            root,
            dry_run=args.dry_run,
            force_register=args.force_register,
            platform_name=toolchain.platform_name,
            plugins_json_path=plugins_json_path,
            auto_plugins_dir=auto_plugins_dir,
        )
        report.steps_completed.append("Antigravity plugin registration")
    else:
        report.registration = check_plugin_registration(
            root,
            platform_name=toolchain.platform_name,
            plugins_json_path=plugins_json_path,
            auto_plugins_dir=auto_plugins_dir,
        )

    elapsed = time.monotonic() - started
    print(f"\n==> Rebuild {'dry-run ' if args.dry_run else ''}succeeded in {elapsed:.1f}s")
    print(f"  Completed: {', '.join(report.steps_completed)}")
    if report.steps_skipped:
        print(f"  Skipped  : {', '.join(report.steps_skipped)}")
    if report.bundle_check and report.bundle_check.ok:
        print(f"  Bundle   : {UI_BUNDLE_REL.as_posix()} ({report.bundle_check.size_bytes / 1024:.1f} KiB)")
    if report.registration is not None:
        _print_registration_summary(report.registration)

    if report.warnings:
        print("\nWarnings:")
        for warn in report.warnings:
            print(f"  - {warn}")

    print("\nNext steps:")
    if include_server:
        print(
            "  - If Antigravity was already open, restart Antigravity (or toggle Financial Planner "
            "off/on in Customizations) so the running MCP server reloads updated Python code."
        )
    elif include_ui:
        print("  - Reopen or refresh the Financial Planner side pane in Antigravity to load the new UI bundle.")
    print("  - Optional local demo preview: `cd ui && npm run harness` (isolated synthetic demo data).")
    return report


def main(argv: Sequence[str] | None = None) -> int:
    if sys.version_info < MIN_PYTHON:
        sys.stderr.write(
            f"[ERROR] Python {MIN_PYTHON[0]}.{MIN_PYTHON[1]}+ is required to run rebuild.py "
            f"(detected {sys.version_info[0]}.{sys.version_info[1]}.{sys.version_info[2]}).\n"
        )
        return 2

    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(line_buffering=True, errors="replace")
        except OSError:
            pass
    if hasattr(sys.stderr, "reconfigure"):
        try:
            sys.stderr.reconfigure(errors="replace")
        except OSError:
            pass

    raw = list(sys.argv[1:] if argv is None else argv)
    parser = build_arg_parser()
    args = parser.parse_args(raw)

    try:
        run_rebuild(args, raw_argv=raw)
        return 0
    except RebuildError as exc:
        sys.stderr.write(f"\n[ERROR] {exc}\n")
        return exc.exit_code
    except KeyboardInterrupt:
        sys.stderr.write("\n[ERROR] Interrupted by user.\n")
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
