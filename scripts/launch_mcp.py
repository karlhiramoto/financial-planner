#!/usr/bin/env python3
"""Cross-platform, stdlib-only MCP launcher for Financial Planner.

Invoked from `mcp_config.json` via `uv run --no-project --no-config --quiet python -I`
before the project virtualenv is activated, so this module must stay compatible with the
Python 3.9+ standard library (system `python3` on hosts without uv-managed Pythons may
be 3.9).

Why this launcher exists:
  - Installed/Marketplace plugins under `~/.gemini/config/plugins/` receive a populated
    `${PLUGIN_DATA}`, so this launcher keeps `${PLUGIN_ROOT}` read-only by pointing
    `UV_PROJECT_ENVIRONMENT` at `${PLUGIN_DATA}/venv`.
  - Source checkouts registered via `~/.gemini/config/plugins.json` currently expand
    `${PLUGIN_DATA}` to `""` in Antigravity. Hardcoding
    `UV_PROJECT_ENVIRONMENT="${PLUGIN_DATA}/venv"` in `mcp_config.json` turns that into
    `"/venv"`, which fails on read-only root filesystems.
  - Data-directory validation is loaded from the single shared stdlib module
    `server/src/financial_planner/_data_dir.py` so the launcher and `runtime.py` never
    drift apart. Absent, blank, unexpanded placeholder, or in-repo values fall back to
    the platform default directory with a stderr notice; explicit invalid/unresolvable
    values fail loudly instead of silently switching to the user's real default ledger.
"""

from __future__ import annotations

import argparse
import errno
import hashlib
import importlib.util
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any
from collections.abc import Mapping, Sequence

_UNEXPANDED_VAR_PREFIXES = ("$PLUGIN_DATA", "$PLUGIN_ROOT")
_DATA_DIR_MOD_CACHE: dict[str, Any] = {}


def _has_control_chars(value: str) -> bool:
    return any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value)


def _safe_resolve_plugin_root(raw: str) -> Path | None:
    if _has_control_chars(raw):
        return None
    try:
        expanded = Path(raw).expanduser()
    except (OSError, ValueError, RuntimeError):
        return None
    if not expanded.is_absolute():
        return None
    ancestor = expanded
    missing_parts: list[str] = []
    while not os.path.lexists(ancestor) and ancestor != ancestor.parent:
        missing_parts.append(ancestor.name)
        ancestor = ancestor.parent
    if ".." in missing_parts:
        return None
    try:
        resolved_base = ancestor.resolve(strict=True)
    except (OSError, ValueError, RuntimeError):
        return None
    return resolved_base.joinpath(*reversed(missing_parts)) if missing_parts else resolved_base


def resolve_plugin_root(raw: str | None, *, script_path: Path | None = None) -> Path:
    """Resolve plugin root, falling back to this script's parent directory if invalid."""
    default_root = (script_path or Path(__file__)).resolve().parents[1]
    if raw is None or _has_control_chars(raw):
        return default_root
    cleaned = raw.strip()
    if not cleaned or "${" in cleaned or any(
        cleaned == p or cleaned.startswith(p + "/") or cleaned.startswith(p + "\\") for p in _UNEXPANDED_VAR_PREFIXES
    ):
        return default_root
    candidate = _safe_resolve_plugin_root(cleaned)
    if candidate is None:
        return default_root
    if (candidate / "server" / "pyproject.toml").is_file():
        return candidate
    return default_root


def _load_data_dir_module(plugin_root: Path) -> Any:
    """Load the single shared stdlib validator `server/src/financial_planner/_data_dir.py`."""
    resolved_root = plugin_root.resolve()
    rel_parts = ("server", "src", "financial_planner", "_data_dir.py")
    cur = resolved_root
    for part in rel_parts:
        cur = cur / part
        if cur.is_symlink():
            raise ImportError("Refusing to load symlinked data-dir validator at '" + str(cur) + "'.")
    mod_path = cur.resolve()
    if not mod_path.is_relative_to(resolved_root):
        raise ImportError("Data-dir validator path escapes plugin root: '" + str(mod_path) + "'.")
    key = str(mod_path)
    if not mod_path.is_file():
        _DATA_DIR_MOD_CACHE.pop(key, None)
        raise ImportError("Missing shared data-dir validator module at '" + key + "'.")
    cached = _DATA_DIR_MOD_CACHE.get(key)
    if cached is not None:
        return cached
    mod_name = "financial_planner_shared_data_dir_" + hashlib.sha256(key.encode("utf-8")).hexdigest()[:12]
    spec = importlib.util.spec_from_file_location(mod_name, key)
    if spec is None or spec.loader is None:
        raise ImportError("Could not load shared data-dir validator module at '" + key + "'.")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    try:
        spec.loader.exec_module(mod)
    except BaseException:
        sys.modules.pop(mod_name, None)
        raise
    _DATA_DIR_MOD_CACHE[key] = mod
    return mod


def find_uv_binary(
    env: Mapping[str, str] | None = None,
    *,
    platform: str | None = None,
    home: Path | None = None,
) -> str | None:
    """Locate `uv` via `$UV`, absolute `PATH` segments, or standard per-OS install locations."""
    base_env = os.environ if env is None else env
    uv_env = (base_env.get("UV") or "").strip()
    if uv_env and os.path.isabs(uv_env) and os.path.isfile(uv_env) and os.access(uv_env, os.X_OK):
        return uv_env

    raw_path = base_env.get("PATH") or ""
    abs_segments = [seg for seg in raw_path.split(os.pathsep) if seg and os.path.isabs(seg)]
    if abs_segments:
        found = shutil.which("uv", path=os.pathsep.join(abs_segments))
        if found and os.path.isabs(found) and os.path.isfile(found) and os.access(found, os.X_OK):
            return found

    plat = sys.platform if platform is None else platform
    candidates: list[Path] = []
    if plat != "win32":
        candidates.extend([Path("/opt/homebrew/bin/uv"), Path("/usr/local/bin/uv")])
    try:
        home_dir: Path | None = Path.home() if home is None else home
    except (OSError, ValueError, RuntimeError):
        home_dir = None
    if home_dir is not None:
        if plat == "win32":
            candidates.extend([home_dir / ".local" / "bin" / "uv.exe", home_dir / ".cargo" / "bin" / "uv.exe"])
        else:
            candidates.extend([home_dir / ".local" / "bin" / "uv", home_dir / ".cargo" / "bin" / "uv"])
    for candidate in candidates:
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return None


def ensure_private_data_dir(data_dir: Path, *, platform: str | None = None) -> None:
    """Create `data_dir` if absent and enforce 0700 permissions on POSIX.

    Pre-existing valid symlinks are resolved earlier by `_data_dir.resolve_data_dir()`;
    any symlink introduced by a TOCTOU race during creation/chmod fails closed with `ELOOP`.
    """
    plat = sys.platform if platform is None else platform
    if data_dir.is_symlink():
        raise OSError(errno.ELOOP, "Refusing to use symlink as data directory: '" + str(data_dir) + "'")
    data_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    if plat != "win32":
        fchmod = getattr(os, "fchmod", None)
        o_directory: int | None = getattr(os, "O_DIRECTORY", None)
        o_nofollow: int | None = getattr(os, "O_NOFOLLOW", None)
        if fchmod is not None and o_directory is not None and o_nofollow is not None:
            try:
                fd = os.open(data_dir, os.O_RDONLY | o_directory | o_nofollow)
            except OSError as exc:
                if exc.errno == errno.ELOOP:
                    raise
                return
            try:
                fchmod(fd, 0o700)
            except OSError:
                pass
            finally:
                os.close(fd)
        else:
            if data_dir.is_symlink():
                raise OSError(errno.ELOOP, "Refusing to use symlink as data directory: '" + str(data_dir) + "'")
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
) -> tuple[str, list[str], dict[str, str], Path, str | None]:
    """Parse launcher flags and return `(uv_bin, cmd, child_env, effective_data_dir, fallback_reason)`.

    A single leading `--` in forwarded args is stripped and remaining args pass straight through
    to `financial-planner-mcp` (where `runtime.resolve_data_dir_arg()` uses the same validator).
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
    data_dir_mod = _load_data_dir_module(plugin_root)
    server_dir = plugin_root / "server"
    effective_data_dir, fallback_reason = data_dir_mod.resolve_data_dir(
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
            "Could not locate `uv` via $UV, PATH, or standard install locations "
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
    return uv_bin, cmd, child_env, effective_data_dir, fallback_reason


def main(argv: Sequence[str] | None = None) -> int:
    try:
        uv_bin, cmd, child_env, effective_data_dir, fallback_reason = build_launch_spec(argv)
    except FileNotFoundError as exc:
        print(str(exc), file=sys.stderr)
        return 127
    except (ValueError, RuntimeError, ImportError) as exc:
        print("financial-planner: " + str(exc), file=sys.stderr)
        return 1

    if fallback_reason is not None:
        print(
            "financial-planner: --data-dir fallback (" + fallback_reason + "); using '" + str(effective_data_dir) + "'",
            file=sys.stderr,
        )

    try:
        ensure_private_data_dir(effective_data_dir)
    except OSError as exc:
        print("Failed to prepare data directory '" + str(effective_data_dir) + "': " + str(exc), file=sys.stderr)
        return 1

    if sys.platform != "win32":
        try:
            os.execve(os.path.abspath(uv_bin), cmd, child_env)  # noqa: S606
        except OSError as exc:
            print("Failed to execute '" + uv_bin + "': " + str(exc), file=sys.stderr)
            return 126
        return 127  # pragma: no cover - unreachable when execve succeeds
    try:
        proc = subprocess.run(cmd, env=child_env, check=False)  # noqa: S603
        return int(proc.returncode)
    except KeyboardInterrupt:
        return 130
    except OSError as exc:
        print("Failed to execute '" + uv_bin + "': " + str(exc), file=sys.stderr)
        return 126


if __name__ == "__main__":
    raise SystemExit(main())
