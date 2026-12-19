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
import io
import json
import os
import posixpath
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import uuid
import zipfile
import zlib
from collections.abc import Callable, Sequence
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Literal

import httpx

from . import __version__ as PACKAGE_VERSION
from .profile import ensure_private_dir

InstallMode = Literal["release_managed", "git_checkout", "marketplace_readonly", "unknown"]

GITHUB_REPO_OWNER = "karlhiramoto"
GITHUB_REPO_NAME = "financial-planner"
UPDATE_CHECK_TTL_HOURS = 24
MIN_NODE_VERSION = (22, 12)

GITHUB_API_BASE = f"https://api.github.com/repos/{GITHUB_REPO_OWNER}/{GITHUB_REPO_NAME}"
GITHUB_LATEST_RELEASE_URL = f"{GITHUB_API_BASE}/releases/latest"
ALLOWED_API_HOSTS: frozenset[str] = frozenset({"api.github.com"})
ALLOWED_DOWNLOAD_HOSTS: frozenset[str] = frozenset(
    {
        "github.com",
        "objects.githubusercontent.com",
        "release-assets.githubusercontent.com",
    }
)
ALLOWED_RELEASE_PAGE_PREFIX = f"https://github.com/{GITHUB_REPO_OWNER}/{GITHUB_REPO_NAME}/releases/"
ALLOWED_GIT_REMOTE_PREFIXES: tuple[str, ...] = ("https://", "ssh://", "git@")

SEMVER_RE = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)$")
NODE_VERSION_RE = re.compile(r"v?(\d+)\.(\d+)")
SHA256_LINE_RE = re.compile(r"^([0-9a-fA-F]{64})\s+\*?(.+)$")
CONTROL_OR_WS_RE = re.compile(r"[\x00-\x20\x7f\\]")
URL_CREDENTIAL_RE = re.compile(r"(https?://)([^/\s@]+)@")
WINDOWS_FORBIDDEN_CHARS_RE = re.compile(r'[:<>"|?*\x00-\x1f\x7f]')
WINDOWS_RESERVED_NAMES: frozenset[str] = frozenset(
    {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
    }
)

UI_BUNDLE_REL = Path("server") / "src" / "financial_planner" / "ui_dist" / "dashboard.html"
UPDATE_STATE_FILENAME = "update_state.json"

CHECK_TIMEOUT_SECONDS = 5.0
DOWNLOAD_TIMEOUT_SECONDS = 30.0
MAX_API_RESPONSE_BYTES = 1 * 1024 * 1024
MAX_CHECKSUMS_BYTES = 256 * 1024
MAX_DOWNLOAD_BYTES = 20 * 1024 * 1024
MAX_ZIP_FILES = 500
MAX_ZIP_SINGLE_FILE_BYTES = 10 * 1024 * 1024
MAX_ZIP_TOTAL_BYTES = 25 * 1024 * 1024
MAX_RELEASE_NOTES_CHARS = 1600
MAX_REDIRECTS = 5
ZIP_CHUNK_BYTES = 65536

_UPDATE_APPLY_LOCK = threading.Lock()
_PROCESS_BOOT_ID = uuid.uuid4().hex
INSTALL_SOURCE_RELEASE_INSTALLER = "github_release_installer"
GIT_COMMAND_TIMEOUT_SECONDS = 180
UI_REBUILD_TIMEOUT_SECONDS = 600


class PluginUpdateError(RuntimeError):
    """Structured error raised when update check or installation fails safely."""


class _CspHtmlInspector(HTMLParser):
    """Strict single-file CSP inspector evaluating every attribute occurrence (first-attribute-wins safe)."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.violations: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag_l = tag.lower()
        if tag_l == "script":
            for k, v in attrs:
                if k.lower() in {"src", "href", "xlink:href"} and (v or "").strip():
                    self.violations.append(f"<script {k.lower()}={(v or '').strip()!r}>")
        elif tag_l == "link":
            for k, v in attrs:
                if k.lower() == "href":
                    href = (v or "").strip()
                    if href and not href.lower().startswith("data:"):
                        self.violations.append(f"<link href={href!r}>")
        elif tag_l == "base":
            for k, v in attrs:
                if k.lower() == "href" and (v or "").strip():
                    self.violations.append(f"<base href={(v or '').strip()!r}>")
        elif tag_l in {"iframe", "frame", "embed"}:
            for k, v in attrs:
                kl = k.lower()
                if kl == "src" and (v or "").strip():
                    self.violations.append(f"<{tag_l} src={(v or '').strip()!r}>")
                elif tag_l == "iframe" and kl == "srcdoc":
                    self.violations.append("<iframe srcdoc=...>")
        elif tag_l == "object":
            for k, v in attrs:
                if k.lower() == "data" and (v or "").strip():
                    self.violations.append(f"<object data={(v or '').strip()!r}>")
        elif tag_l == "meta":
            is_refresh = any(k.lower() == "http-equiv" and (v or "").strip().lower() == "refresh" for k, v in attrs)
            if is_refresh:
                self.violations.append("<meta http-equiv='refresh'>")


CommandRunner = Callable[[Sequence[str], Path], subprocess.CompletedProcess[str]]


def _default_command_runner(cmd: Sequence[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env["PYTHONUTF8"] = "1"
    env["LC_ALL"] = "C"
    cmd_args = [str(p) for p in cmd]
    timeout_sec = UI_REBUILD_TIMEOUT_SECONDS if any("rebuild.py" in a for a in cmd_args) else GIT_COMMAND_TIMEOUT_SECONDS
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


def _redact_git_output(text: str) -> str:
    return URL_CREDENTIAL_RE.sub(r"\1***@", text).strip()


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _parse_iso_utc(raw: Any) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def parse_semver(raw: str | None) -> tuple[int, int, int] | None:
    """Parse strict MAJOR.MINOR.PATCH (optional single leading 'v'); returns None on pre-release or malformed text."""
    if not isinstance(raw, str):
        return None
    m = SEMVER_RE.match(raw.strip())
    if not m:
        return None
    return (int(m.group(1)), int(m.group(2)), int(m.group(3)))


def _canonical_version(raw: str | None) -> str | None:
    parsed = parse_semver(raw)
    if parsed is None:
        return None
    return f"{parsed[0]}.{parsed[1]}.{parsed[2]}"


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
    manifest_path = plugin_root / "plugin.json"
    if manifest_path.is_file():
        try:
            data = json.loads(manifest_path.read_text(encoding="utf-8"))
            ver = str(data.get("version") or "").strip() if isinstance(data, dict) else ""
            if ver:
                return ver
        except (OSError, ValueError):
            pass
    return PACKAGE_VERSION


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


def _has_dot_segment(path: str) -> bool:
    for candidate in (path, urllib.parse.unquote(path)):
        if "\\" in candidate or "\x00" in candidate:
            return True
        for seg in candidate.split("/"):
            if seg in {".", ".."}:
                return True
    return False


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
    tmp = data_dir / f".{UPDATE_STATE_FILENAME}.{os.getpid()}.{threading.get_ident()}.tmp"
    payload = (json.dumps(state, indent=2, sort_keys=True) + "\n").encode("utf-8")
    tmp.write_bytes(payload)
    if sys.platform != "win32":
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
    try:
        for attempt in range(4):
            try:
                tmp.replace(path)
                break
            except PermissionError:
                if attempt == 3:
                    raise
                time.sleep(0.02 * (attempt + 1))
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def _is_cache_fresh(last_checked_at: str | None, *, ttl_hours: int = UPDATE_CHECK_TTL_HOURS) -> bool:
    dt = _parse_iso_utc(last_checked_at)
    if dt is None:
        return False
    age_seconds = (datetime.now(timezone.utc) - dt).total_seconds()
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
    sums: dict[str, str] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        m = SHA256_LINE_RE.match(line)
        if not m:
            continue
        digest = m.group(1).lower()
        raw_name = m.group(2).strip()
        if raw_name.startswith("./"):
            raw_name = raw_name[2:]
        if not raw_name or "/" in raw_name or "\\" in raw_name or raw_name in {".", ".."}:
            continue
        existing = sums.get(raw_name)
        if existing is not None and existing != digest:
            raise PluginUpdateError(f"SHA256SUMS.txt contains conflicting checksums for '{raw_name}'.")
        sums[raw_name] = digest
    return sums


def _safe_zip_member_path(name: str) -> str:
    if not name or "\x00" in name:
        raise PluginUpdateError(f"Unsafe archive member name: {name!r}")
    normalized = name.replace("\\", "/")
    if normalized.startswith("/") or re.match(r"^[A-Za-z]:", normalized):
        raise PluginUpdateError(f"Absolute path in archive is forbidden: {name!r}")
    clean = posixpath.normpath(normalized)
    if clean in {".", ".."} or clean.startswith("../") or "/../" in f"/{clean}/":
        raise PluginUpdateError(f"Path traversal in archive is forbidden: {name!r}")
    for seg in clean.split("/"):
        if not seg or seg in {".", ".."} or seg.endswith((".", " ")) or WINDOWS_FORBIDDEN_CHARS_RE.search(seg):
            raise PluginUpdateError(f"Unsafe path segment in archive: {name!r}")
        stem = seg.split(".", 1)[0].rstrip(" ").upper()
        if stem in WINDOWS_RESERVED_NAMES:
            raise PluginUpdateError(f"Windows reserved filename in archive is forbidden: {name!r}")
    return clean


def _verify_dashboard_html_bytes(raw: bytes) -> None:
    if not raw:
        raise PluginUpdateError("Downloaded dashboard.html is empty.")
    if len(raw) >= MAX_ZIP_SINGLE_FILE_BYTES:
        raise PluginUpdateError("Downloaded dashboard.html exceeds Antigravity's 10 MiB limit.")
    try:
        text = raw.decode("utf-8", errors="strict")
    except UnicodeDecodeError as exc:
        raise PluginUpdateError("Downloaded dashboard.html is not valid UTF-8.") from exc
    inspector = _CspHtmlInspector()
    inspector.feed(text)
    inspector.close()
    if inspector.violations:
        raise PluginUpdateError(f"Downloaded dashboard.html failed CSP check: {', '.join(inspector.violations)}")


def _extract_plugin_zip_stream(zf: zipfile.ZipFile, staging_root: Path, *, expected_version: str) -> list[str]:
    infos = zf.infolist()
    if len(infos) > MAX_ZIP_FILES:
        raise PluginUpdateError(f"Release zip has {len(infos)} entries (max {MAX_ZIP_FILES}).")

    extracted: list[str] = []
    seen_ci: set[str] = set()
    total_actual_bytes = 0

    for info in infos:
        file_type = (info.external_attr >> 16) & 0o170000
        if stat.S_ISLNK(file_type):
            raise PluginUpdateError(f"Symlink entry inside release zip is forbidden: {info.filename!r}")
        if file_type != 0 and not (stat.S_ISREG(file_type) or stat.S_ISDIR(file_type)):
            raise PluginUpdateError(f"Non-regular file entry inside release zip is forbidden: {info.filename!r}")
        if info.is_dir():
            continue

        rel_posix = _safe_zip_member_path(info.filename)
        ci_key = rel_posix.casefold()
        if ci_key in seen_ci:
            raise PluginUpdateError(f"Duplicate or case-colliding zip entry is forbidden: {rel_posix!r}")
        seen_ci.add(ci_key)

        if info.file_size > MAX_ZIP_SINGLE_FILE_BYTES:
            raise PluginUpdateError(f"Zip entry '{rel_posix}' exceeds single-file size limit.")

        dest = (staging_root / rel_posix).resolve()
        try:
            dest.relative_to(staging_root)
        except ValueError as exc:
            raise PluginUpdateError(f"Zip entry escapes staging directory: {rel_posix!r}") from exc

        dest.parent.mkdir(parents=True, exist_ok=True)
        member_bytes = 0
        with zf.open(info, "r") as src_stream, dest.open("wb") as out_stream:
            while True:
                chunk = src_stream.read(ZIP_CHUNK_BYTES)
                if not chunk:
                    break
                member_bytes += len(chunk)
                total_actual_bytes += len(chunk)
                if member_bytes > MAX_ZIP_SINGLE_FILE_BYTES:
                    raise PluginUpdateError(f"Zip entry '{rel_posix}' actual size exceeds single-file limit.")
                if total_actual_bytes > MAX_ZIP_TOTAL_BYTES:
                    raise PluginUpdateError(f"Release zip exceeds {MAX_ZIP_TOTAL_BYTES} byte uncompressed limit.")
                out_stream.write(chunk)

        if sys.platform != "win32":
            unix_perm = (info.external_attr >> 16) & 0o777
            safe_mode = 0o755 if (unix_perm & 0o111) else 0o644
            try:
                os.chmod(dest, safe_mode)
            except OSError:
                pass
        extracted.append(rel_posix)

    required = (
        "plugin.json",
        "mcp_config.json",
        "hooks.json",
        "hooks/readonly_guard.py",
        "RELEASE_METADATA.json",
        UI_BUNDLE_REL.as_posix(),
    )
    missing = [rel for rel in required if not (staging_root / rel).is_file()]
    if missing:
        raise PluginUpdateError(f"Staged release is missing required files: {', '.join(missing)}")

    try:
        manifest = json.loads((staging_root / "plugin.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise PluginUpdateError("Staged plugin.json is invalid JSON.") from exc
    if not isinstance(manifest, dict):
        raise PluginUpdateError("Staged plugin.json must be a JSON object.")
    staged_ver = str(manifest.get("version") or "").strip()
    expected_clean = _canonical_version(expected_version) or expected_version.removeprefix("v")
    if staged_ver != expected_clean:
        raise PluginUpdateError(
            f"Staged plugin.json version ({staged_ver!r}) does not match expected version ({expected_clean!r})."
        )

    _verify_dashboard_html_bytes((staging_root / UI_BUNDLE_REL).read_bytes())
    return sorted(extracted)


def extract_and_verify_plugin_zip(
    zip_source: Path | bytes,
    staging_dir: Path,
    *,
    expected_version: str,
) -> list[str]:
    """Safely stream-extract a release zip (from Path or in-memory bytes) and validate required artifacts."""
    staging_root = staging_dir.resolve()
    staging_root.mkdir(parents=True, exist_ok=True)
    file_obj: Path | io.BytesIO = io.BytesIO(zip_source) if isinstance(zip_source, bytes) else zip_source
    try:
        with zipfile.ZipFile(file_obj, "r") as zf:
            return _extract_plugin_zip_stream(zf, staging_root, expected_version=expected_version)
    except PluginUpdateError:
        raise
    except (zipfile.BadZipFile, zlib.error, RuntimeError, OSError) as exc:
        raise PluginUpdateError(f"Release archive could not be extracted safely: {exc.__class__.__name__}") from exc


def _atomic_copy_file(src: Path, dst: Path) -> None:
    if dst.is_symlink():
        raise PluginUpdateError(f"Refusing to overwrite symlink inside plugin directory: '{dst.name}'.")
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.parent / f".{dst.name}.{os.getpid()}.{threading.get_ident()}.tmp"
    shutil.copyfile(src, tmp)
    if sys.platform != "win32":
        try:
            shutil.copymode(src, tmp)
        except OSError:
            pass
    try:
        for attempt in range(4):
            try:
                tmp.replace(dst)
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


def _atomic_write_bytes(dst: Path, data: bytes) -> None:
    if dst.is_symlink():
        raise PluginUpdateError(f"Refusing to overwrite symlink inside plugin directory: '{dst.name}'.")
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.parent / f".{dst.name}.{os.getpid()}.{threading.get_ident()}.tmp"
    tmp.write_bytes(data)
    try:
        for attempt in range(4):
            try:
                tmp.replace(dst)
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


def _confined_target_path(base_root: Path, rel_posix: str) -> Path:
    """Resolve `base_root / rel_posix`, ensuring no parent/leaf symlink escapes `base_root`."""
    safe_rel = _safe_zip_member_path(rel_posix)
    cur = base_root
    for part in safe_rel.split("/"):
        cur = cur / part
        if cur.is_symlink():
            raise PluginUpdateError(f"Refusing to traverse symlink inside target directory: {safe_rel!r}")
    resolved = cur.resolve()
    try:
        resolved.relative_to(base_root)
    except ValueError as exc:
        raise PluginUpdateError(f"Path escapes target root: {safe_rel!r}") from exc
    return resolved


def _stamp_installer_metadata(staging_dir: Path) -> None:
    """Stamp `install_source = 'github_release_installer'` into staged RELEASE_METADATA.json."""
    meta_path = staging_dir / "RELEASE_METADATA.json"
    if not meta_path.is_file() or meta_path.is_symlink():
        return
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise PluginUpdateError("Staged RELEASE_METADATA.json is invalid JSON.") from exc
    if not isinstance(meta, dict):
        raise PluginUpdateError("Staged RELEASE_METADATA.json must be a JSON object.")
    meta["install_source"] = INSTALL_SOURCE_RELEASE_INSTALLER
    meta_path.write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")


def _sync_staged_into_plugin_root(
    staging_dir: Path,
    plugin_root: Path,
    *,
    rollback_dir: Path,
    failed_rollback_parent: Path | None = None,
) -> int:
    """Apply staged files into plugin_root with strict path confinement, rollback, and Windows cwd-lock safety."""
    resolved_root = plugin_root.resolve()
    resolved_rollback = rollback_dir.resolve()
    resolved_rollback.mkdir(parents=True, exist_ok=True)
    _stamp_installer_metadata(staging_dir)

    old_managed: set[str] = set()
    old_meta_path = resolved_root / "RELEASE_METADATA.json"
    if old_meta_path.is_file() and not old_meta_path.is_symlink():
        try:
            old_meta = json.loads(old_meta_path.read_text(encoding="utf-8"))
            if isinstance(old_meta, dict) and isinstance(old_meta.get("managed_files"), list):
                for raw_entry in old_meta["managed_files"]:
                    if not isinstance(raw_entry, str):
                        continue
                    try:
                        old_managed.add(_safe_zip_member_path(raw_entry))
                    except PluginUpdateError:
                        # Ignore invalid/traversal entries from a corrupted/tampered metadata file.
                        continue
        except (OSError, ValueError):
            pass

    staged_files = sorted(
        _safe_zip_member_path(p.relative_to(staging_dir).as_posix())
        for p in staging_dir.rglob("*")
        if p.is_file()
    )
    staged_set = set(staged_files)

    backed_up_set: set[str] = set()
    for rel in sorted(staged_set | old_managed):
        existing = _confined_target_path(resolved_root, rel)
        if existing.is_file():
            backup_dst = _confined_target_path(resolved_rollback, rel)
            backup_dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(existing, backup_dst)
            if sys.platform != "win32":
                try:
                    shutil.copymode(existing, backup_dst)
                except OSError:
                    pass
            backed_up_set.add(rel)

    staged_by_ci = {rel.casefold(): rel for rel in staged_set}
    overwritten: list[str] = []
    newly_created: list[str] = []
    try:
        ordered = [rel for rel in staged_files if rel != "RELEASE_METADATA.json"]
        if "RELEASE_METADATA.json" in staged_set:
            ordered.append("RELEASE_METADATA.json")

        for rel in ordered:
            dst = _confined_target_path(resolved_root, rel)
            existed = dst.exists()
            _atomic_copy_file(staging_dir / rel, dst)
            if existed:
                overwritten.append(rel)
            else:
                newly_created.append(rel)

        for obsolete in sorted(old_managed - staged_set):
            obs_path = _confined_target_path(resolved_root, obsolete)
            if not obs_path.is_file():
                continue
            same_ci = staged_by_ci.get(obsolete.casefold())
            if same_ci is not None:
                try:
                    if obs_path.samefile(_confined_target_path(resolved_root, same_ci)):
                        continue
                except OSError:
                    continue
            try:
                obs_path.unlink()
                if obsolete in backed_up_set:
                    overwritten.append(obsolete)
            except OSError:
                pass
    except Exception as exc:
        rollback_errors: list[str] = []
        for rel in newly_created:
            if rel in backed_up_set:
                continue
            try:
                p = _confined_target_path(resolved_root, rel)
                if p.is_file():
                    p.unlink()
            except Exception as rb_exc:  # noqa: BLE001
                rollback_errors.append(f"cleanup {rel}: {rb_exc.__class__.__name__}")
        for rel in overwritten:
            if rel not in backed_up_set:
                continue
            try:
                _atomic_copy_file(
                    _confined_target_path(resolved_rollback, rel),
                    _confined_target_path(resolved_root, rel),
                )
            except Exception as rb_exc:  # noqa: BLE001
                rollback_errors.append(f"restore {rel}: {rb_exc.__class__.__name__}")
        if rollback_errors:
            preserved_note = ""
            if failed_rollback_parent is not None and resolved_rollback.is_dir():
                ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
                try:
                    preserved_dir = Path(
                        tempfile.mkdtemp(prefix=f"failed-rollback-{ts}-", dir=str(failed_rollback_parent))
                    )
                    shutil.copytree(resolved_rollback, preserved_dir, dirs_exist_ok=True)
                    preserved_note = f" Original file backups preserved at: {preserved_dir}"
                except (OSError, shutil.Error):
                    preserved_note = " Could not preserve rollback backup directory."
            raise PluginUpdateError(
                f"Plugin update failed ({exc}) and rollback encountered errors: "
                f"{'; '.join(rollback_errors)}.{preserved_note}"
            ) from exc
        raise

    return len(staged_files)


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

    restart_required = head_changed or new_version != PACKAGE_VERSION
    if restart_required:
        if ui_updated:
            msg = (
                f"Updated git checkout to v{new_version} (UI refreshed via {ui_method}). "
                "Restart 'financial-planner_planner' in Antigravity MCP Servers settings (or reload Antigravity) "
                "to activate updated server code."
            )
        else:
            msg = (
                f"Updated git checkout to v{new_version}, but the UI bundle was not rebuilt ({ui_method}). "
                + (" ".join(warnings) + " " if warnings else "")
                + "Restart 'financial-planner_planner' in Antigravity MCP Servers settings to activate updated server code."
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

        return {
            "status": "updated",
            "install_mode": install_mode,
            "previous_version": previous_version,
            "new_version": resolved_target,
            "file_count": file_count,
            "sha256": zip_sha,
            "ui_updated": True,
            "restart_required": resolved_target != PACKAGE_VERSION,
            "release_url": latest_status.get("release_url"),
            "message": (
                f"Updated Financial Planner from v{previous_version} to v{resolved_target} "
                f"({file_count} verified files). Restart 'financial-planner_planner' in Antigravity "
                "MCP Servers settings (or reload Antigravity) to activate the new server version."
            ),
        }
    finally:
        _UPDATE_APPLY_LOCK.release()
