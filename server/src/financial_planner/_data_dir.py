"""Shared stdlib-only data-directory resolution and validation helpers.

Must stay Python 3.9+-compatible with zero third-party or package-relative imports so
both `financial_planner.runtime` and `scripts/launch_mcp.py` (which loads this file
directly via `importlib.util.spec_from_file_location` under `uv run --no-project`)
execute the exact same validation logic and never drift apart.
"""

from __future__ import annotations

import os
import re
import sys
from pathlib import Path
from collections.abc import Mapping

_PLACEHOLDER_LITERALS = frozenset({".", "./", ".\\", "${PLUGIN_DATA}", "$PLUGIN_DATA", "${PLUGIN_ROOT}", "$PLUGIN_ROOT"})
_UNEXPANDED_VAR_PREFIXES = ("$PLUGIN_DATA", "$PLUGIN_ROOT")
_BARE_HOME_LITERALS = frozenset({"~", "~/"})
_WIN_DRIVE_REL_RE = re.compile(r"^[A-Za-z]:(?![\\/])")


def _has_control_chars(value: str) -> bool:
    """Return True if `value` contains ASCII control characters (`\\x00`-`\\x1f`, `\\x7f`)."""
    return any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value)


def _is_placeholder(cleaned: str) -> bool:
    if not cleaned or cleaned in _PLACEHOLDER_LITERALS or cleaned.startswith("${"):
        return True
    for prefix in _UNEXPANDED_VAR_PREFIXES:
        if cleaned == prefix or cleaned.startswith(prefix + "/") or cleaned.startswith(prefix + "\\"):
            return True
    return False


def _is_inside_plugin_root(candidate: Path, resolved_root: Path) -> bool:
    if candidate == resolved_root or candidate.is_relative_to(resolved_root):
        return True
    if os.path.exists(resolved_root):
        for cur in (candidate, *candidate.parents):
            try:
                if os.path.exists(cur) and os.path.samefile(cur, resolved_root):
                    return True
            except OSError:
                continue
    return False


def _is_bare_home(candidate: Path, home: Path | None) -> bool:
    try:
        resolved_home = (Path.home() if home is None else home).resolve()
    except (OSError, ValueError, RuntimeError):
        return False
    if candidate == resolved_home:
        return True
    try:
        if os.path.exists(candidate) and os.path.exists(resolved_home) and os.path.samefile(candidate, resolved_home):
            return True
    except OSError:
        pass
    return False


def _resolve_existing_ancestor(expanded: Path, *, source_label: str, raw_display: str) -> Path:
    ancestor = expanded
    missing_parts = []
    while not os.path.lexists(ancestor) and ancestor != ancestor.parent:
        missing_parts.append(ancestor.name)
        ancestor = ancestor.parent
    # Reject `..` beneath a non-existent segment: `joinpath` would leave it uncollapsed
    # (bypassing root, home, and plugin_root checks) and POSIX `open()` rejects it anyway.
    if ".." in missing_parts:
        raise ValueError(
            "Invalid " + source_label + " " + repr(raw_display) + ": '..' after a non-existent path segment is not allowed."
        )
    try:
        resolved_base = ancestor.resolve(strict=True)
    except (OSError, ValueError, RuntimeError) as exc:
        raise ValueError(
            "Invalid " + source_label + " " + repr(raw_display) + ": path could not be resolved (dangling/unmounted symlink or loop): " + str(exc)
        ) from exc
    return resolved_base.joinpath(*reversed(missing_parts)) if missing_parts else resolved_base


def classify_data_dir_candidate(
    raw: str | Path | None,
    *,
    plugin_root: Path,
    home: Path | None = None,
    source_label: str = "--data-dir",
) -> tuple[Path | None, str | None]:
    """Validate a data directory candidate.

    Returns `(resolved_path, None)` when valid, `(None, fallback_reason)` strictly for
    absent, blank, unexpanded placeholder, or in-repo host inputs, and raises `ValueError`
    for any explicit non-placeholder invalid or unresolvable path so callers never silently
    fall back to the user's real default ledger.
    """
    if raw is None:
        return (None, "not set")
    raw_str = str(raw)
    if _has_control_chars(raw_str):
        raise ValueError("Invalid " + source_label + " " + repr(raw_str) + ": control characters are not allowed.")
    cleaned = raw_str.strip()
    if _is_placeholder(cleaned):
        return (None, "empty or unexpanded placeholder")
    if cleaned in _BARE_HOME_LITERALS:
        raise ValueError("Invalid " + source_label + " " + repr(cleaned) + ": bare home directory is not allowed.")
    try:
        expanded = Path(cleaned).expanduser()
    except (OSError, ValueError, RuntimeError) as exc:
        raise ValueError("Invalid " + source_label + " " + repr(cleaned) + ": " + str(exc)) from exc
    if _WIN_DRIVE_REL_RE.match(cleaned) or not expanded.is_absolute():
        raise ValueError("Invalid " + source_label + " " + repr(cleaned) + ": path must be absolute.")
    resolved = _resolve_existing_ancestor(expanded, source_label=source_label, raw_display=cleaned)
    try:
        resolved_root = plugin_root.resolve()
    except (OSError, ValueError, RuntimeError) as exc:
        raise ValueError("Invalid plugin root " + repr(str(plugin_root)) + ": " + str(exc)) from exc
    if resolved == resolved.parent:
        raise ValueError("Invalid " + source_label + " " + repr(cleaned) + ": filesystem root is not allowed.")
    if _is_inside_plugin_root(resolved, resolved_root):
        return (None, "inside plugin directory")
    if _is_bare_home(resolved, home):
        raise ValueError("Invalid " + source_label + " " + repr(cleaned) + ": bare home directory is not allowed.")
    return (resolved, None)


def default_data_dir(
    *,
    plugin_root: Path,
    env: Mapping[str, str] | None = None,
    platform: str | None = None,
    home: Path | None = None,
) -> Path:
    """Resolve the fallback data directory from env vars or platform defaults."""
    base_env = os.environ if env is None else env
    for var in ("FINANCIAL_PLANNER_DATA_DIR", "PLUGIN_DATA"):
        candidate, _reason = classify_data_dir_candidate(
            base_env.get(var),
            plugin_root=plugin_root,
            home=home,
            source_label=var,
        )
        if candidate is not None:
            return candidate
    plat = sys.platform if platform is None else platform
    if plat == "win32":
        raw_local = base_env.get("LOCALAPPDATA") or ""
        if raw_local.strip():
            # OS env var tolerance: ignore an unusable LOCALAPPDATA (e.g. relative/control-char/in-repo/dangling)
            # before touching Path.home(), whereas user-set FINANCIAL_PLANNER_DATA_DIR/PLUGIN_DATA fail loudly.
            try:
                valid_local, _reason = classify_data_dir_candidate(
                    raw_local,
                    plugin_root=plugin_root,
                    home=home,
                    source_label="LOCALAPPDATA",
                )
                if valid_local is not None:
                    win_candidate, _reason = classify_data_dir_candidate(
                        valid_local / "financial-planner",
                        plugin_root=plugin_root,
                        home=home,
                        source_label="LOCALAPPDATA",
                    )
                    if win_candidate is not None:
                        return win_candidate
            except ValueError:
                pass
        home_dir = Path.home() if home is None else home
        fallback = home_dir / "AppData" / "Local" / "financial-planner"
    else:
        home_dir = Path.home() if home is None else home
        fallback = home_dir / ".local" / "share" / "financial-planner"

    validated, reason = classify_data_dir_candidate(
        fallback,
        plugin_root=plugin_root,
        home=home_dir,
        source_label="default data directory",
    )
    if validated is None:
        raise ValueError(
            "Default data directory '" + str(fallback) + "' is unsafe (" + str(reason) + ")."
        )
    return validated


def resolve_data_dir(
    raw: str | Path | None,
    *,
    plugin_root: Path,
    env: Mapping[str, str] | None = None,
    platform: str | None = None,
    home: Path | None = None,
) -> tuple[Path, str | None]:
    """Resolve `--data-dir`, returning `(effective_data_dir, fallback_reason_or_None)`.

    Raises `ValueError` for explicit non-placeholder invalid or unresolvable inputs.
    """
    candidate, reason = classify_data_dir_candidate(
        raw,
        plugin_root=plugin_root,
        home=home,
        source_label="--data-dir",
    )
    if candidate is not None:
        return (candidate, None)
    return (
        default_data_dir(plugin_root=plugin_root, env=env, platform=platform, home=home),
        reason,
    )
