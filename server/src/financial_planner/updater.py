"""Deterministic, supply-chain-verified plugin update checker & installer.

Supports three Antigravity install topologies:
  1. `release_managed` — Unpacked GitHub Release bundle (writable directory containing
     `RELEASE_METADATA.json`). Updates via SHA-256-verified release zip with streaming
     zip-bomb, zip-slip, symlink, and CSP checks, rollback backup, and Windows-safe
     in-place atomic file replacement.
  2. `git_checkout` — Local git clone (`.git` present). Updates only on a clean working
     tree on `main` via `git pull --ff-only origin main`, then rebuilds UI with Node.js 22.12+
     if present or fetches the matching SHA-256-verified `dashboard-vX.Y.Z.html` release asset.
  3. `marketplace_readonly` — Read-only unpacked plugin (e.g., Antigravity Marketplace).
     Strictly check-only / advisory; never attempts to overwrite Marketplace-managed files.

Invariants:
  - `get_cached_update_status()` makes ZERO outbound network requests and zero disk writes.
  - Never touches `${PLUGIN_DATA}/ledger.db`, `demo_ledger.db`, `profile.yaml`, `imports/`,
    `backups/`, or OS Keyring secrets.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import urllib.parse
import uuid
import zipfile
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

import httpx

from . import __version__ as PACKAGE_VERSION
from ._release_common import (
    ALLOWED_API_HOSTS as ALLOWED_API_HOSTS,
)
from ._release_common import (
    ALLOWED_DOWNLOAD_HOSTS as ALLOWED_DOWNLOAD_HOSTS,
)
from ._release_common import (
    ALLOWED_RELEASE_PAGE_PREFIX as ALLOWED_RELEASE_PAGE_PREFIX,
)
from ._release_common import (
    CONTROL_OR_WS_RE as CONTROL_OR_WS_RE,
)
from ._release_common import (
    GITHUB_API_BASE as GITHUB_API_BASE,
)
from ._release_common import (
    GITHUB_LATEST_RELEASE_URL as GITHUB_LATEST_RELEASE_URL,
)
from ._release_common import (
    GITHUB_REPO_NAME as GITHUB_REPO_NAME,
)
from ._release_common import (
    GITHUB_REPO_OWNER as GITHUB_REPO_OWNER,
)
from ._release_common import (
    INSTALL_SOURCE_RELEASE_INSTALLER as INSTALL_SOURCE_RELEASE_INSTALLER,
)
from ._release_common import (
    MAX_API_RESPONSE_BYTES as MAX_API_RESPONSE_BYTES,
)
from ._release_common import (
    MAX_CHECKSUMS_BYTES as MAX_CHECKSUMS_BYTES,
)
from ._release_common import (
    MAX_DOWNLOAD_BYTES as MAX_DOWNLOAD_BYTES,
)
from ._release_common import (
    MAX_REDIRECTS as MAX_REDIRECTS,
)
from ._release_common import (
    MAX_ZIP_FILES as MAX_ZIP_FILES,
)
from ._release_common import (
    MAX_ZIP_SINGLE_FILE_BYTES as MAX_ZIP_SINGLE_FILE_BYTES,
)
from ._release_common import (
    MAX_ZIP_TOTAL_BYTES as MAX_ZIP_TOTAL_BYTES,
)
from ._release_common import (
    SEMVER_RE as SEMVER_RE,
)
from ._release_common import (
    SHA256_LINE_RE as SHA256_LINE_RE,
)
from ._release_common import (
    UI_BUNDLE_REL as UI_BUNDLE_REL,
)
from ._release_common import (
    WINDOWS_FORBIDDEN_CHARS_RE as WINDOWS_FORBIDDEN_CHARS_RE,
)
from ._release_common import (
    WINDOWS_RESERVED_NAMES as WINDOWS_RESERVED_NAMES,
)
from ._release_common import (
    ZIP_CHUNK_BYTES as ZIP_CHUNK_BYTES,
)
from ._release_common import (
    CspHtmlInspector as _CspHtmlInspector,  # noqa: F401
)
from ._release_common import (
    canonical_version as _canonical_version,
)
from ._release_common import (
    confined_target_path as _common_confined_target_path,
)
from ._release_common import (
    extract_and_verify_plugin_zip as _common_extract_and_verify_plugin_zip,
)
from ._release_common import (
    extract_plugin_zip_stream as _common_extract_plugin_zip_stream,
)
from ._release_common import (
    has_dot_segment as _has_dot_segment,
)
from ._release_common import (
    parse_semver as parse_semver,
)
from ._release_common import (
    parse_sha256sums as _common_parse_sha256sums,
)
from ._release_common import (
    read_plugin_manifest_version as _read_plugin_manifest_version,
)
from ._release_common import (
    safe_zip_member_path as _common_safe_zip_member_path,
)
from ._release_common import (
    stamp_installer_metadata as _common_stamp_installer_metadata,
)
from ._release_common import (
    sync_staged_tree_into_target as _common_sync_staged_tree_into_target,
)
from ._release_common import (
    verify_dashboard_html_bytes as _common_verify_dashboard_html_bytes,
)
from .profile import ensure_private_dir
from .util.atomic import atomic_copy_file as _util_atomic_copy_file
from .util.atomic import atomic_write_bytes as _util_atomic_write_bytes
from .util.dates import parse_iso_utc as _parse_iso_utc
from .util.dates import utc_now_iso as _utc_now_iso

InstallMode = Literal["release_managed", "git_checkout", "marketplace_readonly", "unknown"]

UPDATE_CHECK_TTL_HOURS = 24
MIN_NODE_VERSION = (22, 12)
ALLOWED_GIT_REMOTE_PREFIXES: tuple[str, ...] = ("https://", "ssh://", "git@")
NODE_VERSION_RE = re.compile(r"v?(\d+)\.(\d+)")
URL_CREDENTIAL_RE = re.compile(r"(https?://)([^/\s?#]+)@", re.IGNORECASE)
UPDATE_STATE_FILENAME = "update_state.json"

CHECK_TIMEOUT_SECONDS = 5.0
DOWNLOAD_TIMEOUT_SECONDS = 30.0
MAX_RELEASE_NOTES_CHARS = 1600

_UPDATE_APPLY_LOCK = threading.Lock()
_PROCESS_BOOT_ID = uuid.uuid4().hex
GIT_COMMAND_TIMEOUT_SECONDS = 180
VENV_PREWARM_TIMEOUT_SECONDS = 180
UI_REBUILD_TIMEOUT_SECONDS = 600


class PluginUpdateError(RuntimeError):
    """Structured error raised when update check or installation fails safely."""


CommandRunner = Callable[[Sequence[str], Path], subprocess.CompletedProcess[str]]


def _default_command_runner(
    cmd: Sequence[str],
    cwd: Path,
    *,
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env["PYTHONUTF8"] = "1"
    env["LC_ALL"] = "C"
    if extra_env:
        if "UV_PROJECT_ENVIRONMENT" in extra_env:
            env.pop("VIRTUAL_ENV", None)
        env.update(extra_env)
    cmd_args = [str(p) for p in cmd]
    if any("rebuild.py" in a for a in cmd_args):
        timeout_sec = UI_REBUILD_TIMEOUT_SECONDS
    elif "sync" in cmd_args:
        timeout_sec = VENV_PREWARM_TIMEOUT_SECONDS
    else:
        timeout_sec = GIT_COMMAND_TIMEOUT_SECONDS
    try:
        return subprocess.run(  # noqa: S603
            cmd_args,
            cwd=str(cwd),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=timeout_sec,
        )
    except subprocess.TimeoutExpired as exc:
        exe = Path(cmd_args[0]).name if cmd_args else "command"
        raise PluginUpdateError(f"Update command '{exe}' timed out after {timeout_sec} seconds.") from exc


def _find_uv_binary() -> str | None:
    on_path = shutil.which("uv")
    if on_path:
        return on_path
    home = Path.home()
    candidates = (
        (home / ".local" / "bin" / "uv.exe", home / ".cargo" / "bin" / "uv.exe")
        if sys.platform == "win32"
        else (
            Path("/opt/homebrew/bin/uv"),
            Path("/usr/local/bin/uv"),
            home / ".local" / "bin" / "uv",
            home / ".cargo" / "bin" / "uv",
        )
    )
    for candidate in candidates:
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return None


def _resolve_existing_runtime_venv(
    plugin_root: Path,
    data_dir: Path,
    *,
    install_mode: InstallMode,
) -> Path | None:
    """Locate an already-initialized runtime virtualenv to pre-warm without creating stray venvs."""
    env_venv = (os.environ.get("UV_PROJECT_ENVIRONMENT") or "").strip()
    if env_venv and "${" not in env_venv:
        candidate = Path(env_venv)
        if (candidate / "pyvenv.cfg").is_file():
            return candidate.resolve()
    if install_mode == "release_managed":
        data_venv = data_dir / "venv"
        if (data_venv / "pyvenv.cfg").is_file():
            return data_venv.resolve()
    elif install_mode == "git_checkout":
        repo_venv = plugin_root / "server" / ".venv"
        if (repo_venv / "pyvenv.cfg").is_file():
            return repo_venv.resolve()
    return None


def _prewarm_runtime_venv(
    plugin_root: Path,
    data_dir: Path,
    *,
    install_mode: InstallMode,
    runner: CommandRunner,
) -> tuple[bool, str | None]:
    """Best-effort dependency pre-warm (`uv sync --frozen --no-dev --inexact --no-install-project`).

    Uses `--inexact --no-install-project` so running launcher executables (especially on Windows) and
    existing editable/dev packages stay untouched while updated third-party wheels are installed ahead
    of the MCP restart; the subsequent restart then refreshes editable metadata offline in milliseconds.
    """
    server_dir = plugin_root / "server"
    if not ((server_dir / "pyproject.toml").is_file() and (server_dir / "uv.lock").is_file()):
        return False, None
    target_venv = _resolve_existing_runtime_venv(plugin_root, data_dir, install_mode=install_mode)
    if target_venv is None:
        return False, None

    uv_bin = _find_uv_binary()
    if not uv_bin:
        return (
            False,
            "Could not locate `uv` to pre-warm Python dependencies; the server will sync dependencies on restart.",
        )

    cmd = [
        uv_bin,
        "--directory",
        str(server_dir),
        "sync",
        "--frozen",
        "--no-dev",
        "--inexact",
        "--no-install-project",
    ]
    extra_env = {
        "PYTHONUTF8": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
        "UV_COMPILE_BYTECODE": "1",
        "UV_NO_PROGRESS": "1",
        "UV_PROJECT_ENVIRONMENT": str(target_venv),
    }
    try:
        if runner is _default_command_runner:
            res = _default_command_runner(cmd, plugin_root, extra_env=extra_env)
        else:
            res = runner(cmd, plugin_root)
    except (OSError, PluginUpdateError) as exc:
        detail = _redact_git_output(str(exc))[:300]
        return (
            False,
            f"Could not pre-warm Python dependencies ({detail}). "
            "Restarting the MCP server will retry syncing automatically.",
        )

    if res.returncode == 0:
        return True, None
    raw_err = (res.stderr or "").strip() or (res.stdout or "").strip()
    detail = _redact_git_output(raw_err)[:300] or f"exit {res.returncode}"
    return (
        False,
        f"Could not pre-warm Python dependencies ({detail}). "
        "Restarting the MCP server will retry syncing automatically.",
    )


def _redact_git_output(text: str) -> str:
    return URL_CREDENTIAL_RE.sub(r"\1***@", text).strip()


def is_newer_version(latest: str | None, current: str | None) -> bool:
    latest_t = parse_semver(latest)
    current_t = parse_semver(current)
    if latest_t is None or current_t is None:
        return False
    return latest_t > current_t


def detect_plugin_root(plugin_root: Path | None = None) -> Path:
    """Resolve the active plugin root directory (`${PLUGIN_ROOT}` or repo root)."""
    if plugin_root is not None:
        return Path(plugin_root).resolve()
    env_root = (os.environ.get("PLUGIN_ROOT") or "").strip()
    if env_root:
        candidate = Path(env_root)
        if (candidate / "plugin.json").is_file():
            return candidate.resolve()
    return Path(__file__).resolve().parents[3]


def read_installed_version(plugin_root: Path) -> str:
    """Read plugin version from `plugin.json` (falling back to package `__version__`)."""
    return _read_plugin_manifest_version(plugin_root, default=PACKAGE_VERSION)


def _is_dir_writable(path: Path) -> bool:
    """Read-only writability check (zero temp-file writes inside PLUGIN_ROOT)."""
    return path.is_dir() and os.access(path, os.W_OK)


def detect_install_mode(plugin_root: Path) -> InstallMode:
    """Classify how this plugin installation is managed without writing to disk."""
    root = plugin_root.resolve()
    if not (root / "plugin.json").is_file():
        return "unknown"
    if (root / ".git").exists():
        return "git_checkout"
    if not _is_dir_writable(root):
        return "marketplace_readonly"
    meta_path = root / "RELEASE_METADATA.json"
    if meta_path.is_file() and not meta_path.is_symlink():
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            if isinstance(meta, dict) and meta.get("install_source") == INSTALL_SOURCE_RELEASE_INSTALLER:
                return "release_managed"
        except (OSError, ValueError):
            pass
    return "marketplace_readonly"


def validate_github_url(url: str, *, allowed_hosts: frozenset[str], expect_api: bool = False) -> str:
    """Enforce HTTPS, port 443, zero traversal/credentials, and strict GitHub host/path pinning."""
    cleaned = url.strip()
    if not cleaned or CONTROL_OR_WS_RE.search(cleaned):
        raise PluginUpdateError("Refusing malformed update URL containing whitespace, control chars, or backslashes.")
    parsed = urllib.parse.urlsplit(cleaned)
    if parsed.scheme.lower() != "https":
        raise PluginUpdateError(f"Refusing non-HTTPS update URL: {cleaned!r}")
    if "@" in parsed.netloc or parsed.username or parsed.password:
        raise PluginUpdateError("Refusing URL containing embedded credentials.")
    try:
        port = parsed.port
    except ValueError as exc:
        raise PluginUpdateError("Refusing update URL with invalid port.") from exc
    if port not in (None, 443):
        raise PluginUpdateError(f"Refusing non-standard HTTPS port {port}.")
    host = (parsed.hostname or "").lower()
    if host not in allowed_hosts:
        raise PluginUpdateError(f"Refusing untrusted update host '{host}'.")

    # Confirm httpx.URL agrees on host/scheme to prevent parser differentials.
    try:
        hx = httpx.URL(cleaned)
    except httpx.InvalidURL as exc:
        raise PluginUpdateError("Refusing unparseable update URL.") from exc
    if (hx.scheme or "").lower() != "https" or (hx.host or "").lower() != host:
        raise PluginUpdateError("Refusing update URL with ambiguous host parsing.")

    if _has_dot_segment(parsed.path):
        raise PluginUpdateError("Refusing update URL containing path traversal segments.")

    if expect_api or host == "api.github.com":
        api_prefix = f"/repos/{GITHUB_REPO_OWNER}/{GITHUB_REPO_NAME}/releases"
        if not (parsed.path == api_prefix or parsed.path.startswith(f"{api_prefix}/")):
            raise PluginUpdateError(f"Refusing GitHub API path outside {api_prefix!r}.")
    elif host == "github.com":
        dl_prefix = f"/{GITHUB_REPO_OWNER}/{GITHUB_REPO_NAME}/releases/download/"
        if not parsed.path.startswith(dl_prefix):
            raise PluginUpdateError(f"Refusing GitHub download path outside {dl_prefix!r}.")
    return cleaned


def _sanitize_release_page_url(raw: Any) -> str | None:
    if not isinstance(raw, str):
        return None
    cleaned = raw.strip()
    if CONTROL_OR_WS_RE.search(cleaned):
        return None
    parsed = urllib.parse.urlsplit(cleaned)
    if (
        parsed.scheme.lower() == "https"
        and (parsed.hostname or "").lower() == "github.com"
        and not parsed.username
        and not parsed.password
        and not _has_dot_segment(parsed.path)
        and cleaned.startswith(ALLOWED_RELEASE_PAGE_PREFIX)
    ):
        return cleaned
    return None


def _truncate_release_notes(raw: Any) -> str:
    if not isinstance(raw, str):
        return ""
    text = raw.strip()
    if len(text) <= MAX_RELEASE_NOTES_CHARS:
        return text
    return text[: MAX_RELEASE_NOTES_CHARS - 1].rstrip() + "…"


def _load_update_state(data_dir: Path) -> dict[str, Any]:
    path = data_dir / UPDATE_STATE_FILENAME
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_update_state(data_dir: Path, state: dict[str, Any]) -> None:
    ensure_private_dir(data_dir)
    path = data_dir / UPDATE_STATE_FILENAME
    payload = (json.dumps(state, indent=2, sort_keys=True) + "\n").encode("utf-8")
    _util_atomic_write_bytes(path, payload, private=True, base_delay_seconds=0.02)


def _is_cache_fresh(last_checked_at: str | None, *, ttl_hours: int = UPDATE_CHECK_TTL_HOURS) -> bool:
    dt = _parse_iso_utc(last_checked_at)
    if dt is None:
        return False
    age_seconds = (datetime.now(UTC) - dt).total_seconds()
    return 0.0 <= age_seconds < ttl_hours * 3600.0


def get_cached_update_status(
    data_dir: Path,
    *,
    plugin_root: Path | None = None,
    auto_check_updates: bool = False,
) -> dict[str, Any]:
    """Return strictly local, zero-network, zero-write plugin version & cached update status."""
    root = detect_plugin_root(plugin_root)
    disk_version = read_installed_version(root)
    running_version = PACKAGE_VERSION
    install_mode = detect_install_mode(root)
    state = _load_update_state(data_dir)

    latest_version = _canonical_version(state.get("latest_version"))
    last_checked_at = str(state.get("last_checked_at") or "").strip() or None
    pending_restart_version = _canonical_version(state.get("pending_restart_version"))
    # Invalidate stale restart markers once running matches disk or disk moved to another version.
    if pending_restart_version and (
        pending_restart_version == running_version or pending_restart_version != disk_version
    ):
        pending_restart_version = None
    if not pending_restart_version and is_newer_version(disk_version, running_version):
        pending_restart_version = disk_version
    if not pending_restart_version:
        boot_id = str(state.get("pending_restart_boot_id") or "").strip()
        pending_head = str(state.get("pending_restart_head") or "").strip()
        if boot_id == _PROCESS_BOOT_ID and pending_head:
            pending_restart_version = f"{disk_version} ({pending_head[:7]})"

    effective_current = disk_version if parse_semver(disk_version) is not None else running_version
    update_available = is_newer_version(latest_version, effective_current)
    cache_fresh = _is_cache_fresh(last_checked_at)
    can_self_update = install_mode in {"release_managed", "git_checkout"}

    return {
        "current_version": effective_current,
        "running_version": running_version,
        "install_mode": install_mode,
        "can_self_update": can_self_update,
        "auto_check_updates": bool(auto_check_updates),
        "ui_bundle_present": (root / UI_BUNDLE_REL).is_file(),
        "last_checked_at": last_checked_at,
        "latest_version": latest_version,
        "latest_tag": str(state.get("latest_tag") or "").strip() or (f"v{latest_version}" if latest_version else None),
        "update_available": update_available,
        "release_url": _sanitize_release_page_url(state.get("release_url")),
        "release_notes": _truncate_release_notes(state.get("release_notes")),
        "published_at": str(state.get("published_at") or "").strip() or None,
        "pending_restart_version": pending_restart_version,
        "should_auto_check": bool(auto_check_updates) and not cache_fresh,
        "cached": True,
    }


def _http_get_pinned(
    url: str,
    *,
    allowed_hosts: frozenset[str],
    expect_api: bool = False,
    headers: dict[str, str] | None = None,
    timeout: float = CHECK_TIMEOUT_SECONDS,
    max_bytes: int = MAX_API_RESPONSE_BYTES,
    http_client: httpx.Client | None = None,
) -> tuple[int, dict[str, str], bytes]:
    """Perform a GET request following redirects manually while validating every hop against allowed_hosts."""
    current_url = validate_github_url(url, allowed_hosts=allowed_hosts, expect_api=expect_api)
    req_headers = {
        "User-Agent": f"financial-planner/{PACKAGE_VERSION}",
        **(headers or {}),
    }

    owns_client = http_client is None
    client = http_client or httpx.Client(timeout=timeout, follow_redirects=False)
    try:
        for _ in range(MAX_REDIRECTS + 1):
            with client.stream("GET", current_url, headers=req_headers, follow_redirects=False) as resp:
                status = resp.status_code
                resp_headers = {k.lower(): v for k, v in resp.headers.items()}
                if status in {301, 302, 303, 307, 308}:
                    location = resp_headers.get("location", "").strip()
                    if not location:
                        raise PluginUpdateError("GitHub redirect response missing Location header.")
                    next_url = urllib.parse.urljoin(current_url, location)
                    current_url = validate_github_url(
                        next_url,
                        allowed_hosts=allowed_hosts,
                        expect_api=expect_api,
                    )
                    # Strip GitHub API Accept/If-None-Match headers when redirecting to CDN asset host.
                    if not expect_api:
                        req_headers = {"User-Agent": f"financial-planner/{PACKAGE_VERSION}"}
                    continue

                if status == 304:
                    return 304, resp_headers, b""

                chunks: list[bytes] = []
                total = 0
                for chunk in resp.iter_bytes():
                    total += len(chunk)
                    if total > max_bytes:
                        raise PluginUpdateError(f"Response exceeded {max_bytes} byte safety cap.")
                    chunks.append(chunk)
                return status, resp_headers, b"".join(chunks)
        raise PluginUpdateError("Too many HTTP redirects while contacting GitHub Releases.")
    except httpx.HTTPError as exc:
        raise PluginUpdateError(f"Could not reach GitHub Releases: {exc.__class__.__name__}") from exc
    finally:
        if owns_client:
            client.close()


def _prune_stale_pending_restart(state: dict[str, Any], plugin_root: Path) -> None:
    pending = _canonical_version(state.get("pending_restart_version"))
    disk_ver = read_installed_version(plugin_root)
    if pending and (pending == PACKAGE_VERSION or pending != disk_ver):
        state["pending_restart_version"] = None
    boot_id = str(state.get("pending_restart_boot_id") or "").strip()
    if boot_id and boot_id != _PROCESS_BOOT_ID:
        state["pending_restart_head"] = None
        state["pending_restart_boot_id"] = None


def check_for_updates(
    data_dir: Path,
    *,
    plugin_root: Path | None = None,
    auto_check_updates: bool = False,
    force: bool = False,
    http_client: httpx.Client | None = None,
) -> dict[str, Any]:
    """Check GitHub Releases for a newer version, respecting 24h TTL and ETag caching."""
    root = detect_plugin_root(plugin_root)
    cached = get_cached_update_status(
        data_dir,
        plugin_root=root,
        auto_check_updates=auto_check_updates,
    )
    if not force and _is_cache_fresh(cached["last_checked_at"]):
        return cached

    state = _load_update_state(data_dir)
    _prune_stale_pending_restart(state, root)
    headers: dict[str, str] = {"Accept": "application/vnd.github+json"}
    prev_etag = str(state.get("etag") or "").strip()
    if prev_etag and not force:
        headers["If-None-Match"] = prev_etag

    status, resp_headers, body = _http_get_pinned(
        GITHUB_LATEST_RELEASE_URL,
        allowed_hosts=ALLOWED_API_HOSTS,
        expect_api=True,
        headers=headers,
        timeout=CHECK_TIMEOUT_SECONDS,
        max_bytes=MAX_API_RESPONSE_BYTES,
        http_client=http_client,
    )

    now_iso = _utc_now_iso()
    if status == 304:
        state["last_checked_at"] = now_iso
        _save_update_state(data_dir, state)
        refreshed = get_cached_update_status(
            data_dir,
            plugin_root=root,
            auto_check_updates=auto_check_updates,
        )
        refreshed["cached"] = True
        return refreshed

    if status == 404:
        state.update(
            {
                "last_checked_at": now_iso,
                "latest_version": None,
                "latest_tag": None,
                "release_url": None,
                "release_notes": "",
                "published_at": None,
                "etag": None,
                "assets": {},
            }
        )
        _save_update_state(data_dir, state)
        refreshed = get_cached_update_status(
            data_dir,
            plugin_root=root,
            auto_check_updates=auto_check_updates,
        )
        refreshed["cached"] = False
        refreshed["message"] = "No published GitHub Releases found yet."
        return refreshed

    if status != 200:
        raise PluginUpdateError(f"GitHub Releases API returned HTTP {status}.")

    try:
        release_data = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise PluginUpdateError("GitHub Releases API returned malformed JSON.") from exc
    if not isinstance(release_data, dict):
        raise PluginUpdateError("Unexpected GitHub Releases API response shape.")

    tag = str(release_data.get("tag_name") or "").strip()
    latest_ver = _canonical_version(tag)
    if latest_ver is None:
        raise PluginUpdateError(f"Latest release tag '{tag}' is not a valid semver release (vMAJOR.MINOR.PATCH).")

    assets_map: dict[str, str] = {}
    raw_assets = release_data.get("assets")
    if isinstance(raw_assets, list):
        for asset in raw_assets:
            if not isinstance(asset, dict):
                continue
            name = str(asset.get("name") or "").strip()
            dl_url = str(asset.get("browser_download_url") or "").strip()
            if name and dl_url:
                try:
                    assets_map[name] = validate_github_url(dl_url, allowed_hosts=ALLOWED_DOWNLOAD_HOSTS)
                except PluginUpdateError:
                    continue

    state.update(
        {
            "last_checked_at": now_iso,
            "latest_version": latest_ver,
            "latest_tag": tag,
            "release_url": _sanitize_release_page_url(release_data.get("html_url")),
            "release_notes": _truncate_release_notes(release_data.get("body")),
            "published_at": str(release_data.get("published_at") or "").strip() or None,
            "etag": resp_headers.get("etag") or prev_etag or None,
            "assets": assets_map,
        }
    )
    _save_update_state(data_dir, state)

    refreshed = get_cached_update_status(
        data_dir,
        plugin_root=root,
        auto_check_updates=auto_check_updates,
    )
    refreshed["cached"] = False
    return refreshed


def parse_sha256sums(text: str) -> dict[str, str]:
    """Parse `SHA256SUMS.txt` strictly: bare filenames (or `./<name>`) only, rejecting conflicting duplicates."""
    return _common_parse_sha256sums(text, error_cls=PluginUpdateError)


def _safe_zip_member_path(name: str) -> str:
    return _common_safe_zip_member_path(name, error_cls=PluginUpdateError)


def _verify_dashboard_html_bytes(raw: bytes) -> None:
    _common_verify_dashboard_html_bytes(raw, error_cls=PluginUpdateError)


def _extract_plugin_zip_stream(zf: zipfile.ZipFile, staging_root: Path, *, expected_version: str) -> list[str]:
    return _common_extract_plugin_zip_stream(
        zf,
        staging_root,
        expected_version=expected_version,
        max_files=MAX_ZIP_FILES,
        max_single_file_bytes=MAX_ZIP_SINGLE_FILE_BYTES,
        max_total_bytes=MAX_ZIP_TOTAL_BYTES,
        error_cls=PluginUpdateError,
    )


def extract_and_verify_plugin_zip(
    zip_source: Path | bytes,
    staging_dir: Path,
    *,
    expected_version: str,
) -> list[str]:
    """Safely stream-extract a release zip (from Path or in-memory bytes) and validate required artifacts."""
    return _common_extract_and_verify_plugin_zip(
        zip_source,
        staging_dir,
        expected_version=expected_version,
        max_files=MAX_ZIP_FILES,
        max_single_file_bytes=MAX_ZIP_SINGLE_FILE_BYTES,
        max_total_bytes=MAX_ZIP_TOTAL_BYTES,
        error_cls=PluginUpdateError,
    )


def _atomic_copy_file(src: Path, dst: Path) -> None:
    _util_atomic_copy_file(src, dst, reject_symlink=True, symlink_error_cls=PluginUpdateError)


def _atomic_write_bytes(dst: Path, data: bytes) -> None:
    _util_atomic_write_bytes(dst, data, reject_symlink=True, symlink_error_cls=PluginUpdateError)


def _confined_target_path(base_root: Path, rel_posix: str) -> Path:
    """Resolve `base_root / rel_posix`, ensuring no parent/leaf symlink escapes `base_root`."""
    return _common_confined_target_path(base_root, rel_posix, error_cls=PluginUpdateError)


def _stamp_installer_metadata(staging_dir: Path) -> None:
    """Stamp `install_source = 'github_release_installer'` into staged RELEASE_METADATA.json."""
    _common_stamp_installer_metadata(staging_dir, error_cls=PluginUpdateError)


def _sync_staged_into_plugin_root(
    staging_dir: Path,
    plugin_root: Path,
    *,
    rollback_dir: Path,
    failed_rollback_parent: Path | None = None,
) -> int:
    """Apply staged files into plugin_root with strict path confinement, rollback, and Windows cwd-lock safety."""
    return _common_sync_staged_tree_into_target(
        staging_dir,
        plugin_root,
        rollback_dir=rollback_dir,
        failed_rollback_parent=failed_rollback_parent,
        copy_file=_atomic_copy_file,
        error_cls=PluginUpdateError,
    )


def _fetch_verified_release_asset(
    *,
    tag: str,
    asset_name: str,
    assets_map: dict[str, str],
    max_bytes: int,
    http_client: httpx.Client | None = None,
) -> tuple[bytes, str]:
    sums_url = assets_map.get("SHA256SUMS.txt") or (
        f"https://github.com/{GITHUB_REPO_OWNER}/{GITHUB_REPO_NAME}/releases/download/{tag}/SHA256SUMS.txt"
    )
    asset_url = assets_map.get(asset_name) or (
        f"https://github.com/{GITHUB_REPO_OWNER}/{GITHUB_REPO_NAME}/releases/download/{tag}/{asset_name}"
    )

    sums_status, _, sums_bytes = _http_get_pinned(
        sums_url,
        allowed_hosts=ALLOWED_DOWNLOAD_HOSTS,
        timeout=DOWNLOAD_TIMEOUT_SECONDS,
        max_bytes=MAX_CHECKSUMS_BYTES,
        http_client=http_client,
    )
    if sums_status != 200:
        raise PluginUpdateError(f"Could not download SHA256SUMS.txt for {tag} (HTTP {sums_status}).")
    try:
        sums_text = sums_bytes.decode("utf-8", errors="strict")
    except UnicodeDecodeError as exc:
        raise PluginUpdateError(f"SHA256SUMS.txt for {tag} is not valid UTF-8.") from exc
    sums = parse_sha256sums(sums_text)
    expected_sha = sums.get(asset_name)
    if not expected_sha:
        raise PluginUpdateError(f"SHA256SUMS.txt for {tag} is missing a checksum for '{asset_name}'.")

    dl_status, _, payload = _http_get_pinned(
        asset_url,
        allowed_hosts=ALLOWED_DOWNLOAD_HOSTS,
        timeout=DOWNLOAD_TIMEOUT_SECONDS,
        max_bytes=max_bytes,
        http_client=http_client,
    )
    if dl_status != 200:
        raise PluginUpdateError(f"Could not download '{asset_name}' for {tag} (HTTP {dl_status}).")
    actual_sha = hashlib.sha256(payload).hexdigest()
    if not hmac.compare_digest(actual_sha, expected_sha):
        raise PluginUpdateError(
            f"SHA-256 verification failed for '{asset_name}': expected {expected_sha}, got {actual_sha}."
        )
    return payload, actual_sha


def _has_supported_node_toolchain(plugin_root: Path, runner: CommandRunner) -> bool:
    node_bin = shutil.which("node")
    npm_bin = shutil.which("npm")
    if not node_bin or not npm_bin:
        return False
    try:
        res = runner([node_bin, "--version"], plugin_root)
    except (OSError, PluginUpdateError):
        return False
    if res.returncode != 0:
        return False
    m = NODE_VERSION_RE.search((res.stdout or res.stderr).strip())
    if not m:
        return False
    return (int(m.group(1)), int(m.group(2))) >= MIN_NODE_VERSION


def _update_git_checkout(
    plugin_root: Path,
    data_dir: Path,
    *,
    previous_version: str,
    latest_version: str | None,
    latest_assets: dict[str, str],
    runner: CommandRunner,
    http_client: httpx.Client | None,
    restart_hint: str | None = None,
) -> dict[str, Any]:
    git_bin = shutil.which("git")
    if not git_bin:
        raise PluginUpdateError("`git` is not installed on PATH; cannot fast-forward this git checkout.")

    top_res = runner([git_bin, "rev-parse", "--show-toplevel"], plugin_root)
    top_text = top_res.stdout.strip()
    if top_res.returncode != 0 or not top_text or Path(top_text).resolve() != plugin_root.resolve():
        raise PluginUpdateError("Plugin directory is not a valid git repository root.")

    remote_res = runner([git_bin, "remote", "get-url", "origin"], plugin_root)
    remote_url = remote_res.stdout.strip()
    if remote_res.returncode == 0 and remote_url:
        if not remote_url.startswith(ALLOWED_GIT_REMOTE_PREFIXES):
            raise PluginUpdateError(
                "Refusing to auto-update git checkout with an unsupported origin remote protocol "
                "(expected https://, ssh://, or git@)."
            )

    branch_res = runner([git_bin, "branch", "--show-current"], plugin_root)
    branch = branch_res.stdout.strip()
    if branch_res.returncode != 0 or branch != "main":
        raise PluginUpdateError(
            f"Refusing to auto-update git checkout on branch '{branch or 'detached'}'. "
            "Switch to 'main' (or update manually) so active development branches are never overwritten."
        )

    status_res = runner([git_bin, "status", "--porcelain"], plugin_root)
    if status_res.returncode != 0 or status_res.stdout.strip():
        raise PluginUpdateError(
            "Refusing to auto-update git checkout with uncommitted local changes. "
            "Commit or stash your changes first, then retry."
        )

    head_before_res = runner([git_bin, "rev-parse", "HEAD"], plugin_root)
    head_before = head_before_res.stdout.strip() if head_before_res.returncode == 0 else ""

    fetch_res = runner([git_bin, "fetch", "origin", "main"], plugin_root)
    if fetch_res.returncode != 0:
        raise PluginUpdateError(
            f"`git fetch origin main` failed: {_redact_git_output(fetch_res.stderr or fetch_res.stdout)}"
        )

    pull_res = runner([git_bin, "pull", "--ff-only", "origin", "main"], plugin_root)
    if pull_res.returncode != 0:
        raise PluginUpdateError(
            f"`git pull --ff-only origin main` failed: {_redact_git_output(pull_res.stderr or pull_res.stdout)}"
        )

    head_after_res = runner([git_bin, "rev-parse", "HEAD"], plugin_root)
    head_after = head_after_res.stdout.strip() if head_after_res.returncode == 0 else ""
    head_changed = bool(head_before and head_after and head_before != head_after)

    tag_res = runner([git_bin, "tag", "--points-at", "HEAD"], plugin_root)
    exact_tags = {line.strip() for line in tag_res.stdout.splitlines() if line.strip()} if tag_res.returncode == 0 else set()

    new_version = read_installed_version(plugin_root)
    clean_new_ver = _canonical_version(new_version)
    ui_dst = plugin_root / UI_BUNDLE_REL
    ui_updated = False
    ui_method = "unchanged"
    warnings: list[str] = []

    def _try_fetch_exact_tag_ui() -> bool:
        if clean_new_ver is None or f"v{clean_new_ver}" not in exact_tags:
            return False
        tag = f"v{clean_new_ver}"
        asset_name = f"dashboard-{tag}.html"
        matching_assets = latest_assets if clean_new_ver == latest_version else {}
        html_bytes, _ = _fetch_verified_release_asset(
            tag=tag,
            asset_name=asset_name,
            assets_map=matching_assets,
            max_bytes=MAX_ZIP_SINGLE_FILE_BYTES,
            http_client=http_client,
        )
        _verify_dashboard_html_bytes(html_bytes)
        _atomic_write_bytes(ui_dst, html_bytes)
        return True

    # Skip UI rebuild/download when HEAD did not move and dashboard.html is already built.
    if head_changed or not ui_dst.is_file():
        rebuild_script = plugin_root / "rebuild.py"
        if rebuild_script.is_file() and _has_supported_node_toolchain(plugin_root, runner):
            build_err: str | None = None
            try:
                ui_res = runner([sys.executable, str(rebuild_script), "--ui-only"], plugin_root)
                if ui_res.returncode == 0:
                    ui_updated = True
                    ui_method = "local_vite_build"
                else:
                    build_err = _redact_git_output(ui_res.stderr or ui_res.stdout)[:400] or f"exit {ui_res.returncode}"
            except PluginUpdateError as exc:
                build_err = str(exc)

            if not ui_updated:
                try:
                    if _try_fetch_exact_tag_ui():
                        ui_updated = True
                        ui_method = "prebuilt_release_html_fallback"
                        warnings.append(
                            f"Local UI rebuild failed ({build_err}); fell back to verified release dashboard.html."
                        )
                    else:
                        ui_method = "build_failed"
                        warnings.append(
                            f"Git checkout updated, but local UI rebuild failed ({build_err}). "
                            "Run `python rebuild.py --ui-only` manually."
                        )
                except PluginUpdateError as fb_exc:
                    ui_method = "build_failed"
                    warnings.append(
                        f"Git checkout updated, local UI rebuild failed ({build_err}), "
                        f"and prebuilt UI fallback failed ({fb_exc}). Run `python rebuild.py --ui-only` manually."
                    )
        else:
            if clean_new_ver is not None and f"v{clean_new_ver}" in exact_tags:
                try:
                    _try_fetch_exact_tag_ui()
                    ui_updated = True
                    ui_method = "prebuilt_release_html"
                except PluginUpdateError as fb_exc:
                    ui_method = "prebuilt_fetch_failed"
                    warnings.append(
                        f"Git checkout updated to v{clean_new_ver}, but fetching prebuilt dashboard.html failed ({fb_exc}). "
                        "Run `python rebuild.py --ui-only` with Node.js 22.12+."
                    )
            else:
                ui_method = "skipped_untagged_head"
                warnings.append(
                    "Node.js 22.12+ is not installed and HEAD is not at a published release tag; "
                    "kept existing dashboard.html to avoid UI/server version skew. "
                    "Run `python rebuild.py --ui-only` with Node.js 22.12+ or wait for the next GitHub Release."
                )

    state = _load_update_state(data_dir)
    if new_version != PACKAGE_VERSION:
        state["pending_restart_version"] = new_version
        state["pending_restart_head"] = None
        state["pending_restart_boot_id"] = None
    elif head_changed and head_after:
        state["pending_restart_version"] = None
        state["pending_restart_head"] = head_after[:12]
        state["pending_restart_boot_id"] = _PROCESS_BOOT_ID
    else:
        _prune_stale_pending_restart(state, plugin_root)
    _save_update_state(data_dir, state)

    venv_prewarmed = False
    if head_changed:
        venv_prewarmed, venv_warn = _prewarm_runtime_venv(
            plugin_root,
            data_dir,
            install_mode="git_checkout",
            runner=runner,
        )
        if venv_warn:
            warnings.append(venv_warn)

    restart_required = head_changed or new_version != PACKAGE_VERSION
    if restart_required:
        effective_restart_ui = (
            restart_hint
            if restart_hint is not None
            else (
                "Restart 'financial-planner_planner' in Antigravity MCP Servers settings (or reload Antigravity) "
                "to activate updated server code."
            )
        )
        effective_restart_no_ui = (
            restart_hint
            if restart_hint is not None
            else "Restart 'financial-planner_planner' in Antigravity MCP Servers settings to activate updated server code."
        )
        if ui_updated:
            msg = (
                f"Updated git checkout to v{new_version} (UI refreshed via {ui_method}). "
                + (" ".join(warnings) + " " if warnings else "")
                + effective_restart_ui
            )
        else:
            msg = (
                f"Updated git checkout to v{new_version}, but the UI bundle was not rebuilt ({ui_method}). "
                + (" ".join(warnings) + " " if warnings else "")
                + effective_restart_no_ui
            )
    elif warnings:
        msg = f"Git checkout is already up to date (v{new_version}), but: {' '.join(warnings)}"
    else:
        msg = f"Git checkout is already up to date (v{new_version})."

    result: dict[str, Any] = {
        "status": "updated" if restart_required else "up_to_date",
        "install_mode": "git_checkout",
        "previous_version": previous_version,
        "new_version": new_version,
        "ui_updated": ui_updated,
        "ui_method": ui_method,
        "venv_prewarmed": venv_prewarmed,
        "restart_required": restart_required,
        "release_url": _sanitize_release_page_url(state.get("release_url")),
        "message": msg,
    }
    if warnings:
        result["warnings"] = warnings
    return result


def apply_plugin_update(
    data_dir: Path,
    *,
    plugin_root: Path | None = None,
    auto_check_updates: bool = False,
    target_version: str | None = None,
    http_client: httpx.Client | None = None,
    runner: CommandRunner = _default_command_runner,
    restart_hint: str | None = None,
) -> dict[str, Any]:
    """Download, verify, and atomically apply a plugin update according to install mode."""
    if not _UPDATE_APPLY_LOCK.acquire(blocking=False):
        raise PluginUpdateError("Another plugin update is already in progress.")

    try:
        root = detect_plugin_root(plugin_root)
        install_mode = detect_install_mode(root)
        previous_version = read_installed_version(root)

        if install_mode == "marketplace_readonly":
            return {
                "status": "managed_by_marketplace",
                "install_mode": install_mode,
                "previous_version": previous_version,
                "new_version": previous_version,
                "ui_updated": False,
                "venv_prewarmed": False,
                "restart_required": False,
                "message": (
                    "This installation is read-only / managed by Antigravity Marketplace. "
                    "Antigravity updates Marketplace plugins automatically when a new version is published."
                ),
            }

        if install_mode == "unknown":
            raise PluginUpdateError("Could not locate plugin.json in plugin root; cannot update safely.")

        # Validate explicit target_version BEFORE hitting the network.
        requested_version: str | None = None
        if target_version is not None and target_version.strip():
            requested_version = _canonical_version(target_version)
            if requested_version is None:
                raise PluginUpdateError(
                    f"Invalid target_version '{target_version}'. Expected MAJOR.MINOR.PATCH or vMAJOR.MINOR.PATCH."
                )
            if install_mode == "git_checkout":
                raise PluginUpdateError(
                    "Pinning target_version is only supported for release-managed installs; "
                    "git checkouts always fast-forward origin/main."
                )

        # Refresh release metadata first so we have authoritative latest tag & asset URLs.
        # In git_checkout mode, a GitHub API failure (e.g. 403 rate limit) must NOT block `git pull`.
        metadata_warning: str | None = None
        if install_mode == "git_checkout":
            try:
                latest_status = check_for_updates(
                    data_dir,
                    plugin_root=root,
                    auto_check_updates=auto_check_updates,
                    force=True,
                    http_client=http_client,
                )
            except PluginUpdateError as exc:
                latest_status = {}
                metadata_warning = f"GitHub Releases metadata check failed ({exc}); continued with git pull."
        else:
            latest_status = check_for_updates(
                data_dir,
                plugin_root=root,
                auto_check_updates=auto_check_updates,
                force=True,
                http_client=http_client,
            )
        state = _load_update_state(data_dir)
        raw_assets = state.get("assets")
        latest_assets: dict[str, str] = (
            {str(k): str(v) for k, v in raw_assets.items() if isinstance(k, str) and isinstance(v, str)}
            if isinstance(raw_assets, dict) and not metadata_warning
            else {}
        )

        if install_mode == "git_checkout":
            git_res = _update_git_checkout(
                root,
                data_dir,
                previous_version=previous_version,
                latest_version=latest_status.get("latest_version"),
                latest_assets=latest_assets,
                runner=runner,
                http_client=http_client,
                restart_hint=restart_hint,
            )
            if metadata_warning:
                git_res.setdefault("warnings", []).append(metadata_warning)
                git_res["message"] = f"{git_res['message']} ({metadata_warning})"
            return git_res

        # release_managed mode
        resolved_target = requested_version or _canonical_version(latest_status.get("latest_version"))
        if resolved_target is None:
            raise PluginUpdateError("No valid GitHub Release version is available to install yet.")
        if not is_newer_version(resolved_target, previous_version):
            if requested_version and parse_semver(requested_version) != parse_semver(previous_version):
                raise PluginUpdateError(
                    f"Refusing to downgrade Financial Planner from v{previous_version} to v{resolved_target}."
                )
            return {
                "status": "up_to_date",
                "install_mode": install_mode,
                "previous_version": previous_version,
                "new_version": previous_version,
                "ui_updated": False,
                "venv_prewarmed": False,
                "restart_required": False,
                "release_url": latest_status.get("release_url"),
                "message": f"Financial Planner is already up to date (v{previous_version}).",
            }

        tag = f"v{resolved_target}"
        zip_name = f"financial-planner-{tag}-plugin.zip"
        zip_bytes, zip_sha = _fetch_verified_release_asset(
            tag=tag,
            asset_name=zip_name,
            assets_map=latest_assets if resolved_target == latest_status.get("latest_version") else {},
            max_bytes=MAX_DOWNLOAD_BYTES,
            http_client=http_client,
        )

        cache_root = ensure_private_dir(data_dir / "update_cache")
        with tempfile.TemporaryDirectory(prefix="fp-update-", dir=str(cache_root)) as tmp_str:
            tmp_dir = Path(tmp_str)
            staging_dir = tmp_dir / "staging"
            rollback_dir = tmp_dir / "rollback"
            extract_and_verify_plugin_zip(zip_bytes, staging_dir, expected_version=resolved_target)
            try:
                file_count = _sync_staged_into_plugin_root(
                    staging_dir,
                    root,
                    rollback_dir=rollback_dir,
                    failed_rollback_parent=cache_root,
                )
            except PluginUpdateError:
                raise
            except OSError as exc:
                raise PluginUpdateError(f"Could not write updated plugin files safely: {exc.__class__.__name__}") from exc

        fresh_state = _load_update_state(data_dir)
        if resolved_target != PACKAGE_VERSION:
            fresh_state["pending_restart_version"] = resolved_target
        else:
            fresh_state["pending_restart_version"] = None
        _save_update_state(data_dir, fresh_state)

        venv_prewarmed, venv_warn = _prewarm_runtime_venv(
            root,
            data_dir,
            install_mode="release_managed",
            runner=runner,
        )
        warnings: list[str] = [venv_warn] if venv_warn else []

        effective_restart = (
            restart_hint
            if restart_hint is not None
            else (
                "Restart 'financial-planner_planner' in Antigravity "
                "MCP Servers settings (or reload Antigravity) to activate the new server version."
            )
        )
        msg = (
            f"Updated Financial Planner from v{previous_version} to v{resolved_target} "
            f"({file_count} verified files). {effective_restart}"
        )
        if warnings:
            msg = f"{msg} ({' '.join(warnings)})"

        result_payload: dict[str, Any] = {
            "status": "updated",
            "install_mode": install_mode,
            "previous_version": previous_version,
            "new_version": resolved_target,
            "file_count": file_count,
            "sha256": zip_sha,
            "ui_updated": True,
            "venv_prewarmed": venv_prewarmed,
            "restart_required": resolved_target != PACKAGE_VERSION,
            "release_url": latest_status.get("release_url"),
            "message": msg,
        }
        if warnings:
            result_payload["warnings"] = warnings
        return result_payload
    finally:
        _UPDATE_APPLY_LOCK.release()
