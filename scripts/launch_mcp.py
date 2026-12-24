#!/usr/bin/env python3
"""Cross-platform, stdlib-only MCP launcher for Financial Planner.

Invoked from `mcp_config.json` via `uv run --no-project --no-config --quiet python -I`
before the project virtualenv is activated, so this module must depend only on the
Python 3.12+ standard library.

Why this launcher exists:
  - Installed/Marketplace plugins under `~/.gemini/config/plugins/` receive a populated
    `${PLUGIN_DATA}`, so this launcher keeps `${PLUGIN_ROOT}` read-only by pointing
    `UV_PROJECT_ENVIRONMENT` at `${PLUGIN_DATA}/venv`.
  - Source checkouts registered via `~/.gemini/config/plugins.json` currently expand
    `${PLUGIN_DATA}` to `""` in Antigravity. Hardcoding
    `UV_PROJECT_ENVIRONMENT="${PLUGIN_DATA}/venv"` in `mcp_config.json` turns that into
    `"/venv"`, which fails on read-only root filesystems. This launcher detects empty,
    unexpanded, relative, root, home, control-char, loop, or in-repo data dirs and falls
    back to the platform default data directory (`~/.local/share/financial-planner` or
    `%LOCALAPPDATA%\\financial-planner`).
"""

from __future__ import annotations

import argparse
import errno
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path

_INVALID_DATA_DIR_LITERALS = frozenset({".", "./", ".\\", "~", "~/", "${PLUGIN_DATA}", "$PLUGIN_DATA", "${PLUGIN_ROOT}", "$PLUGIN_ROOT"})
_UNEXPANDED_VAR_PREFIXES = ("$PLUGIN_DATA", "$PLUGIN_ROOT")
_WIN_DRIVE_REL_RE = re.compile(r"^[A-Za-z]:(?![\\/])")


def _has_control_chars(value: str) -> bool:
    return any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value)


def _safe_resolve_path(raw: str) -> Path | None:
    """Expand `~` and resolve a path, rejecting control chars, bad `~user`, and symlink loops."""
    if _has_control_chars(raw):
        return None
    try:
        expanded = Path(raw).expanduser()
    except (OSError, ValueError, RuntimeError):
        return None
    # Reject relative paths (including Windows drive-relative paths like `C:` or `C:foo`)
    # so host CWD can never redirect `--data-dir` or `--plugin-root`.
    if _WIN_DRIVE_REL_RE.match(raw) or not expanded.is_absolute():
        return None
    try:
        ancestor = expanded
        missing_parts: list[str] = []
        while not os.path.lexists(ancestor) and ancestor != ancestor.parent:
            missing_parts.append(ancestor.name)
            ancestor = ancestor.parent
        # Reject `..` beneath a non-existent segment: `joinpath` would leave it uncollapsed
        # (bypassing root, home, and plugin_root checks) and POSIX `open()` rejects it anyway.
        if ".." in missing_parts:
            return None
        resolved_base = ancestor.resolve(strict=True)
        resolved = resolved_base.joinpath(*reversed(missing_parts)) if missing_parts else resolved_base
    except (OSError, ValueError, RuntimeError):
        return None
    return resolved


def resolve_plugin_root(raw: str | None, *, script_path: Path | None = None) -> Path:
    """Resolve plugin root, falling back to this script's parent directory if invalid."""
    default_root = (script_path or Path(__file__)).resolve().parents[1]
    if raw is None:
        return default_root
    cleaned = raw.strip()
    if not cleaned or "${" in cleaned or any(
        cleaned == p or cleaned.startswith((f"{p}/", f"{p}\\")) for p in _UNEXPANDED_VAR_PREFIXES
    ):
        return default_root
    candidate = _safe_resolve_path(cleaned)
    if candidate is None:
        return default_root
    if (candidate / "server" / "pyproject.toml").is_file():
        return candidate
    return default_root


def validate_data_dir_candidate(
    raw: str | None,
    *,
    plugin_root: Path,
    home: Path | None = None,
) -> Path | None:
    """Return a safe resolved absolute data dir, or `None` if empty, placeholder, relative, root, bare home, or in-repo."""
    if raw is None:
        return None
    cleaned = raw.strip()
    if (
        not cleaned
        or cleaned in _INVALID_DATA_DIR_LITERALS
        or "${" in cleaned
        or any(cleaned == p or cleaned.startswith((f"{p}/", f"{p}\\")) for p in _UNEXPANDED_VAR_PREFIXES)
    ):
        return None
    candidate = _safe_resolve_path(cleaned)
    if candidate is None:
        return None
    try:
        resolved_root = plugin_root.resolve()
    except (OSError, ValueError, RuntimeError):
        return None
    # Reject filesystem roots (e.g., "/" or "C:\\") so venv never resolves to "/venv".
    if candidate == candidate.parent:
        return None
    if candidate == resolved_root or candidate.is_relative_to(resolved_root):
        return None
    # Catch case-insensitive filesystems (e.g. macOS APFS / Windows NTFS) where caller
    # casing differs from on-disk casing and `is_relative_to` returns False.
    if os.path.exists(resolved_root):
        for cur in (candidate, *candidate.parents):
            try:
                if os.path.exists(cur) and os.path.samefile(cur, resolved_root):
                    return None
            except OSError:
                continue
    try:
        resolved_home = (Path.home() if home is None else home).resolve()
    except (OSError, ValueError, RuntimeError):
        resolved_home = None
    if resolved_home is not None:
        if candidate == resolved_home:
            return None
        try:
            if os.path.exists(candidate) and os.path.exists(resolved_home) and os.path.samefile(candidate, resolved_home):
                return None
        except OSError:
            pass
    return candidate


def default_data_dir(
    *,
    plugin_root: Path,
    env: Mapping[str, str],
    platform: str | None = None,
    home: Path | None = None,
) -> Path:
    """Resolve the fallback data dir (aligns with `financial_planner.runtime.default_data_dir()`)."""
    for var in ("FINANCIAL_PLANNER_DATA_DIR", "PLUGIN_DATA"):
        candidate = validate_data_dir_candidate(env.get(var), plugin_root=plugin_root, home=home)
        if candidate is not None:
            return candidate
    plat = sys.platform if platform is None else platform
    home_dir = Path.home() if home is None else home
    if plat == "win32":
        local_app_data = (env.get("LOCALAPPDATA") or "").strip()
        if local_app_data:
            valid_local = validate_data_dir_candidate(local_app_data, plugin_root=plugin_root, home=home_dir)
            if valid_local is not None:
                win_candidate = valid_local / "financial-planner"
                validated = validate_data_dir_candidate(str(win_candidate), plugin_root=plugin_root, home=home_dir)
                if validated is not None:
                    return validated
        fallback = home_dir / "AppData" / "Local" / "financial-planner"
    else:
        fallback = home_dir / ".local" / "share" / "financial-planner"

    validated_fallback = validate_data_dir_candidate(str(fallback), plugin_root=plugin_root, home=home_dir)
    if validated_fallback is None:
        raise ValueError(
            f"Default data directory '{fallback}' resolves to an unsafe location (root, home, symlink loop, or inside plugin root)."
        )
    return validated_fallback


def resolve_data_dir(
    raw: str | None,
    *,
    plugin_root: Path,
    env: Mapping[str, str],
    platform: str | None = None,
    home: Path | None = None,
) -> Path:
    """Resolve `--data-dir` safely, falling back to `default_data_dir()` when unusable."""
    candidate = validate_data_dir_candidate(raw, plugin_root=plugin_root, home=home)
    if candidate is not None:
        return candidate
    return default_data_dir(plugin_root=plugin_root, env=env, platform=platform, home=home)


def find_uv_binary(
    env: Mapping[str, str] | None = None,
    *,
    platform: str | None = None,
    home: Path | None = None,
) -> str | None:
    """Locate the `uv` executable on absolute `PATH` segments or in standard per-OS install locations."""
    raw_path = os.environ.get("PATH", "") if env is None else (env.get("PATH") or "")
    abs_segments = [seg for seg in raw_path.split(os.pathsep) if seg and os.path.isabs(seg)]
    if abs_segments:
        found = shutil.which("uv", path=os.pathsep.join(abs_segments))
        if found and os.path.isabs(found) and os.path.isfile(found) and os.access(found, os.X_OK):
            return found
    plat = sys.platform if platform is None else platform
    home_dir = Path.home() if home is None else home
    candidates: tuple[Path, ...] = (
        (
            home_dir / ".local" / "bin" / "uv.exe",
            home_dir / ".cargo" / "bin" / "uv.exe",
        )
        if plat == "win32"
        else (
            Path("/opt/homebrew/bin/uv"),
            Path("/usr/local/bin/uv"),
            home_dir / ".local" / "bin" / "uv",
            home_dir / ".cargo" / "bin" / "uv",
        )
    )
    for candidate in candidates:
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return None


def ensure_private_data_dir(data_dir: Path, *, platform: str | None = None) -> None:
    """Create `data_dir` if absent and enforce 0700 permissions on POSIX, failing closed on symlinks."""
    plat = sys.platform if platform is None else platform
    if data_dir.is_symlink():
        raise OSError(errno.ELOOP, f"Refusing to use symlink as data directory: '{data_dir}'")
    data_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    if plat != "win32":
        if hasattr(os, "fchmod") and hasattr(os, "O_DIRECTORY") and hasattr(os, "O_NOFOLLOW"):
            try:
                fd = os.open(data_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            except OSError as exc:
                if exc.errno == errno.ELOOP:
                    raise
                return
            try:
                os.fchmod(fd, 0o700)
            except OSError:
                pass
            finally:
                os.close(fd)
        else:
            if data_dir.is_symlink():
                raise OSError(errno.ELOOP, f"Refusing to use symlink as data directory: '{data_dir}'")
            try:
                os.chmod(data_dir, 0o700)
            except OSError:
                pass


def build_launch_spec(
    argv: Sequence[str] | None = None,
    *,
    env: Mapping[str, str] | None = None,
    script_path: Path | None = None,
    platform: str | None = None,
    home: Path | None = None,
) -> tuple[str, list[str], dict[str, str], Path]:
    """Parse launcher flags and return `(uv_bin, cmd, child_env, effective_data_dir)`.

    A single leading `--` in forwarded args is stripped and remaining args pass straight through
    to `financial-planner-mcp` (where `runtime.resolve_data_dir_arg()` also validates `--data-dir`).
    """
    parser = argparse.ArgumentParser(add_help=False, allow_abbrev=False)
    parser.add_argument("--plugin-root", type=str, default=None)
    parser.add_argument("--data-dir", type=str, default=None)
    parser.add_argument("--uv-offline", action="store_true")
    parsed, extra_args = parser.parse_known_args(list(sys.argv[1:] if argv is None else argv))
    if extra_args and extra_args[0] == "--":
        extra_args = extra_args[1:]
    if any(arg == "--data-dir" or arg.startswith("--data-dir=") for arg in extra_args):
        raise ValueError(
            "Duplicate `--data-dir` passed after `--`; pass `--data-dir` before `--` so venv and ledger stay aligned."
        )

    base_env = os.environ if env is None else env
    plugin_root = resolve_plugin_root(parsed.plugin_root, script_path=script_path)
    server_dir = plugin_root / "server"
    effective_data_dir = resolve_data_dir(
        parsed.data_dir,
        plugin_root=plugin_root,
        env=base_env,
        platform=platform,
        home=home,
    )
    venv_dir = effective_data_dir / "venv"

    uv_bin = find_uv_binary(base_env, platform=platform, home=home)
    if not uv_bin:
        raise FileNotFoundError(
            "Could not locate `uv` on PATH or standard install locations "
            "(/opt/homebrew/bin, /usr/local/bin, ~/.local/bin, ~/.cargo/bin). "
            "Install `uv` from https://docs.astral.sh/uv/getting-started/installation/."
        )

    child_env = dict(base_env)
    for var in (
        "VIRTUAL_ENV",
        "UV_PROJECT",
        "UV_LOCKED",
        "UV_ACTIVE",
        "UV_NO_SYNC",
        "UV_NO_PROJECT",
        "PYTHONPATH",
        "PYTHONHOME",
    ):
        child_env.pop(var, None)
    child_env["UV_PROJECT_ENVIRONMENT"] = str(venv_dir)
    child_env.setdefault("PYTHONUTF8", "1")
    child_env.setdefault("PYTHONDONTWRITEBYTECODE", "1")
    child_env.setdefault("UV_COMPILE_BYTECODE", "1")
    child_env.setdefault("UV_NO_PROGRESS", "1")

    cmd: list[str] = [uv_bin, "--directory", str(server_dir), "run", "--frozen"]
    if parsed.uv_offline:
        cmd.append("--offline")
    cmd.extend(["financial-planner-mcp", "--data-dir", str(effective_data_dir), *extra_args])
    return uv_bin, cmd, child_env, effective_data_dir


def main(argv: Sequence[str] | None = None) -> int:
    try:
        uv_bin, cmd, child_env, effective_data_dir = build_launch_spec(argv)
    except FileNotFoundError as exc:
        print(str(exc), file=sys.stderr)
        return 127
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 1

    try:
        ensure_private_data_dir(effective_data_dir)
    except OSError as exc:
        print(f"Failed to prepare data directory '{effective_data_dir}': {exc}", file=sys.stderr)
        return 1

    if sys.platform != "win32":
        try:
            os.execve(os.path.abspath(uv_bin), cmd, child_env)  # noqa: S606
        except OSError as exc:
            print(f"Failed to execute '{uv_bin}': {exc}", file=sys.stderr)
            return 126
        return 127  # pragma: no cover - unreachable when execve succeeds
    try:
        proc = subprocess.run(cmd, env=child_env, check=False)  # noqa: S603
        return int(proc.returncode)
    except KeyboardInterrupt:
        return 0
    except OSError as exc:
        print(f"Failed to execute '{uv_bin}': {exc}", file=sys.stderr)
        return 126


if __name__ == "__main__":
    raise SystemExit(main())
