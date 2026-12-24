#!/usr/bin/env python3
# /// script
# requires-python = ">=3.12"
# dependencies = []
# ///
"""Zero-Node.js, zero-git installer and updater for Financial Planner (Google Antigravity).

Downloads a SHA-256-verified, pre-built plugin bundle from GitHub Releases and installs
or atomically updates `~/.gemini/config/plugins/financial-planner/` so end users never
need Node.js, npm, or manual `git pull && python rebuild.py`.

Privacy invariant:
    Only warms `${PLUGIN_DATA}/venv` (the disposable Python runtime virtualenv) when
    pre-syncing dependencies; NEVER reads, modifies, or deletes `ledger.db`,
    `profile.yaml`, `imports/`, `backups/`, or OS Keyring secrets.

Typical usage:
    python install_plugin.py                         # Install/update and pre-warm runtime venv
    python install_plugin.py --version v0.2.0        # Install a specific release tag
    python install_plugin.py --use-system-uv-index   # Re-lock installed copy for firewalled mirrors
    python install_plugin.py --skip-venv-sync        # Skip pre-warming ${PLUGIN_DATA}/venv
    python install_plugin.py --check-only            # Check installed vs. latest release without writing
    python install_plugin.py --dry-run               # Show planned actions without modifying disk
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import http.client
import io
import json
import os
import posixpath
import re
import shutil
import ssl
import stat
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
import zlib
from collections.abc import Callable, Sequence
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

GITHUB_REPO_OWNER = "karlhiramoto"
GITHUB_REPO_NAME = "financial-planner"
GITHUB_API_BASE = f"https://api.github.com/repos/{GITHUB_REPO_OWNER}/{GITHUB_REPO_NAME}"
PLUGIN_DIR_NAME = "financial-planner"
INSTALL_SOURCE_RELEASE_INSTALLER = "github_release_installer"
MIN_PYTHON = (3, 12)

ALLOWED_API_HOSTS: frozenset[str] = frozenset({"api.github.com"})
ALLOWED_DOWNLOAD_HOSTS: frozenset[str] = frozenset(
    {
        "github.com",
        "objects.githubusercontent.com",
        "release-assets.githubusercontent.com",
    }
)

MAX_ZIP_FILES = 500
MAX_ZIP_SINGLE_FILE_BYTES = 10 * 1024 * 1024
MAX_ZIP_TOTAL_BYTES = 25 * 1024 * 1024
MAX_DOWNLOAD_BYTES = 20 * 1024 * 1024
ZIP_CHUNK_BYTES = 65536
HTTP_TIMEOUT_SECONDS = 20
VENV_SYNC_TIMEOUT_SECONDS = 300
SEMVER_RE = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)$")
SHA256_LINE_RE = re.compile(r"^([0-9a-fA-F]{64})\s+\*?(.+)$")
CONTROL_OR_WS_RE = re.compile(r"[\x00-\x20\x7f\\]")
URL_CREDENTIAL_RE = re.compile(r"(https?://)([^/\s?#]+)@", re.IGNORECASE)
WINDOWS_LOCK_ERROR_RE = re.compile(r"(?:os error 32|being used by another process)", re.IGNORECASE)
WINDOWS_FORBIDDEN_CHARS_RE = re.compile(r'[:<>"|?*\x00-\x1f\x7f]')
MACOS_SYSTEM_CA_BUNDLE = Path("/etc/ssl/cert.pem")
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


class InstallError(RuntimeError):
    """Raised when downloading, verifying, or installing a release fails."""


class _CspHtmlInspector(HTMLParser):
    """Strict CSP single-file HTML inspector evaluating every attribute occurrence."""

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


class _PinnedHostRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Allow redirects only across verified HTTPS GitHub release hosts."""

    def __init__(self, allowed_hosts: frozenset[str]) -> None:
        super().__init__()
        self._allowed_hosts = allowed_hosts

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
        validate_https_url(resolved, self._allowed_hosts)
        return super().redirect_request(req, fp, code, msg, headers, resolved)


def _has_dot_segment(path: str) -> bool:
    for candidate in (path, urllib.parse.unquote(path)):
        if "\\" in candidate or "\x00" in candidate:
            return True
        for seg in candidate.split("/"):
            if seg in {".", ".."}:
                return True
    return False


def validate_https_url(url: str, allowed_hosts: frozenset[str]) -> str:
    """Enforce HTTPS, port 443, zero credentials/traversal, and strict host/path pinning."""
    cleaned = url.strip()
    if not cleaned or CONTROL_OR_WS_RE.search(cleaned):
        raise InstallError("Refusing malformed URL containing whitespace, control characters, or backslashes.")
    parsed = urllib.parse.urlsplit(cleaned)
    if parsed.scheme.lower() != "https":
        raise InstallError(f"Refusing non-HTTPS URL: {cleaned!r}")
    if "@" in parsed.netloc or parsed.username or parsed.password:
        raise InstallError("Refusing URL containing embedded credentials.")
    try:
        port = parsed.port
    except ValueError as exc:
        raise InstallError("Refusing URL with invalid port.") from exc
    if port not in (None, 443):
        raise InstallError(f"Refusing non-standard HTTPS port {port}.")
    host = (parsed.hostname or "").lower()
    if host not in allowed_hosts:
        raise InstallError(f"Refusing untrusted download host '{host}' (expected one of {sorted(allowed_hosts)}).")
    if _has_dot_segment(parsed.path):
        raise InstallError("Refusing URL containing path traversal segments.")
    if host == "github.com":
        expected_prefix = f"/{GITHUB_REPO_OWNER}/{GITHUB_REPO_NAME}/releases/download/"
        if not parsed.path.startswith(expected_prefix):
            raise InstallError(f"Refusing GitHub URL outside {expected_prefix!r}: {parsed.path!r}")
    if host == "api.github.com":
        expected_prefix = f"/repos/{GITHUB_REPO_OWNER}/{GITHUB_REPO_NAME}/releases"
        if not (parsed.path == expected_prefix or parsed.path.startswith(f"{expected_prefix}/")):
            raise InstallError(f"Refusing GitHub API URL outside {expected_prefix!r}: {parsed.path!r}")
    return cleaned


def _capath_has_certs(capath: str | None) -> bool:
    if not capath:
        return False
    p = Path(capath)
    if not p.is_dir():
        return False
    try:
        return any(entry.is_file() and not entry.name.startswith(".") for entry in p.iterdir())
    except OSError:
        return False


def _build_ssl_context() -> ssl.SSLContext | None:
    """Fall back to macOS's system CA bundle when Homebrew/custom Python has no usable default certs."""
    if sys.platform != "darwin":
        return None
    if os.environ.get("SSL_CERT_FILE") or os.environ.get("SSL_CERT_DIR"):
        return None
    verify_paths = ssl.get_default_verify_paths()
    if verify_paths.cafile or _capath_has_certs(verify_paths.capath):
        return None
    if MACOS_SYSTEM_CA_BUNDLE.is_file():
        return ssl.create_default_context(cafile=str(MACOS_SYSTEM_CA_BUNDLE))
    return None


def default_fetch_bytes(url: str, *, allowed_hosts: frozenset[str], max_bytes: int = MAX_DOWNLOAD_BYTES) -> bytes:
    """Download bytes over HTTPS with strict host pinning and size cap."""
    safe_url = validate_https_url(url, allowed_hosts)
    req = urllib.request.Request(  # noqa: S310  # scheme & host strictly pinned by validate_https_url
        safe_url,
        headers={
            "Accept": "application/vnd.github+json" if "api.github.com" in safe_url else "application/octet-stream",
            "User-Agent": "financial-planner-installer/1.0",
        },
        method="GET",
    )
    try:
        handlers: list[urllib.request.BaseHandler] = [_PinnedHostRedirectHandler(allowed_hosts)]
        ssl_ctx = _build_ssl_context()
        if ssl_ctx is not None:
            handlers.append(urllib.request.HTTPSHandler(context=ssl_ctx))
        opener = urllib.request.build_opener(*handlers)
        with opener.open(req, timeout=HTTP_TIMEOUT_SECONDS) as resp:  # noqa: S310
            chunks: list[bytes] = []
            total = 0
            while True:
                chunk = resp.read(65536)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    raise InstallError(f"Download exceeded {max_bytes} byte safety cap: {safe_url}")
                chunks.append(chunk)
            return b"".join(chunks)
    except urllib.error.HTTPError as exc:
        raise InstallError(f"GitHub returned HTTP {exc.code} for {safe_url}.") from exc
    except (urllib.error.URLError, http.client.HTTPException, ssl.SSLError, OSError) as exc:
        raise InstallError(f"Network error reaching {safe_url}: {exc}") from exc


def parse_semver(raw: str) -> tuple[int, int, int] | None:
    m = SEMVER_RE.match(raw.strip())
    if not m:
        return None
    return (int(m.group(1)), int(m.group(2)), int(m.group(3)))


def parse_sha256sums(text: str) -> dict[str, str]:
    """Parse standard `SHA256SUMS.txt` strictly (bare filenames or `./<name>`, rejecting conflicting duplicates)."""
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
            raise InstallError(f"SHA256SUMS.txt contains conflicting checksums for '{raw_name}'.")
        sums[raw_name] = digest
    return sums


def _safe_zip_member_path(name: str) -> str:
    if not name or "\x00" in name:
        raise InstallError(f"Unsafe zip member name: {name!r}")
    normalized = name.replace("\\", "/")
    if normalized.startswith("/") or re.match(r"^[A-Za-z]:", normalized):
        raise InstallError(f"Absolute path in release zip is forbidden: {name!r}")
    clean = posixpath.normpath(normalized)
    if clean in {".", ".."} or clean.startswith("../") or "/../" in f"/{clean}/":
        raise InstallError(f"Path traversal in release zip is forbidden: {name!r}")
    for seg in clean.split("/"):
        if not seg or seg in {".", ".."} or seg.endswith((".", " ")) or WINDOWS_FORBIDDEN_CHARS_RE.search(seg):
            raise InstallError(f"Unsafe path segment in release zip: {name!r}")
        stem = seg.split(".", 1)[0].rstrip(" ").upper()
        if stem in WINDOWS_RESERVED_NAMES:
            raise InstallError(f"Windows reserved filename in release zip is forbidden: {name!r}")
    return clean


def _extract_plugin_zip_stream(zf: zipfile.ZipFile, staging_root: Path, *, expected_version: str) -> list[str]:
    infos = zf.infolist()
    if len(infos) > MAX_ZIP_FILES:
        raise InstallError(f"Release zip has {len(infos)} entries (limit: {MAX_ZIP_FILES}).")

    extracted_files: list[str] = []
    seen_ci: set[str] = set()
    total_actual_bytes = 0

    for info in infos:
        file_type = (info.external_attr >> 16) & 0o170000
        if stat.S_ISLNK(file_type):
            raise InstallError(f"Symlink entry inside release zip is forbidden: {info.filename!r}")
        if file_type != 0 and not (stat.S_ISREG(file_type) or stat.S_ISDIR(file_type)):
            raise InstallError(f"Non-regular file entry inside release zip is forbidden: {info.filename!r}")
        if info.is_dir():
            continue

        rel_posix = _safe_zip_member_path(info.filename)
        ci_key = rel_posix.casefold()
        if ci_key in seen_ci:
            raise InstallError(f"Duplicate or case-colliding zip entry is forbidden: {rel_posix!r}")
        seen_ci.add(ci_key)

        if info.file_size > MAX_ZIP_SINGLE_FILE_BYTES:
            raise InstallError(f"Zip entry '{rel_posix}' ({info.file_size} bytes) exceeds single-file cap.")

        dest = (staging_root / rel_posix).resolve()
        try:
            dest.relative_to(staging_root)
        except ValueError as exc:
            raise InstallError(f"Zip entry escapes staging root: {rel_posix!r}") from exc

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
                    raise InstallError(f"Zip entry '{rel_posix}' actual size exceeds single-file cap.")
                if total_actual_bytes > MAX_ZIP_TOTAL_BYTES:
                    raise InstallError(f"Release zip uncompressed size exceeds {MAX_ZIP_TOTAL_BYTES} byte cap.")
                out_stream.write(chunk)

        if sys.platform != "win32":
            unix_perm = (info.external_attr >> 16) & 0o777
            safe_mode = 0o755 if (unix_perm & 0o111) else 0o644
            try:
                os.chmod(dest, safe_mode)
            except OSError:
                pass
        extracted_files.append(rel_posix)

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
        raise InstallError(f"Staged release bundle is missing required files: {', '.join(missing)}")

    # Conditional check keeps legacy releases (e.g. v1.2.1) valid while requiring
    # `scripts/launch_mcp.py` whenever staged `mcp_config.json` references it.
    try:
        mcp_cfg = json.loads((staging_root / "mcp_config.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise InstallError("Staged mcp_config.json is invalid JSON.") from exc
    if not isinstance(mcp_cfg, dict):
        raise InstallError("Staged mcp_config.json must be a JSON object.")
    if "mcpServers" in mcp_cfg:
        servers = mcp_cfg["mcpServers"]
        if not isinstance(servers, dict):
            raise InstallError("Staged mcp_config.json 'mcpServers' must be a JSON object.")
        references_launcher = False
        for srv_name, srv in servers.items():
            if not isinstance(srv, dict):
                raise InstallError(f"Staged mcp_config.json server '{srv_name}' must be a JSON object.")
            candidates: list[str] = []
            if "command" in srv:
                if not isinstance(srv["command"], str):
                    raise InstallError(f"Staged mcp_config.json server '{srv_name}' command must be a string.")
                candidates.append(srv["command"])
            if "args" in srv:
                srv_args = srv["args"]
                if not isinstance(srv_args, list) or not all(isinstance(arg, str) for arg in srv_args):
                    raise InstallError(f"Staged mcp_config.json server '{srv_name}' args must be a list of strings.")
                candidates.extend(srv_args)
            if any(
                "scripts/launch_mcp.py" in posixpath.normpath(val.replace("\\", "/")).casefold()
                for val in candidates
            ):
                references_launcher = True
                break
        if references_launcher:
            launcher_path = _confined_target_path(staging_root, "scripts/launch_mcp.py")
            if not launcher_path.is_file():
                raise InstallError(
                    "Staged release bundle references scripts/launch_mcp.py in mcp_config.json, "
                    "but scripts/launch_mcp.py is missing or not a regular file."
                )
            if "_data_dir.py" in launcher_path.read_text(encoding="utf-8", errors="ignore"):
                data_dir_mod_path = _confined_target_path(staging_root, "server/src/financial_planner/_data_dir.py")
                if not data_dir_mod_path.is_file():
                    raise InstallError(
                        "Staged scripts/launch_mcp.py requires server/src/financial_planner/_data_dir.py, "
                        "but it is missing or not a regular file."
                    )

    try:
        manifest = json.loads((staging_root / "plugin.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise InstallError("Staged plugin.json is invalid JSON.") from exc
    if not isinstance(manifest, dict):
        raise InstallError("Staged plugin.json must be a JSON object.")
    staged_ver = str(manifest.get("version") or "").strip()
    expected_clean = expected_version.removeprefix("v")
    if staged_ver != expected_clean:
        raise InstallError(
            f"Staged plugin.json version ({staged_ver!r}) does not match expected version ({expected_clean!r})."
        )

    html_bytes = (staging_root / UI_BUNDLE_REL).read_bytes()
    if not html_bytes or len(html_bytes) >= MAX_ZIP_SINGLE_FILE_BYTES:
        raise InstallError("Staged dashboard.html is empty or exceeds Antigravity 10 MiB limit.")
    try:
        html_text = html_bytes.decode("utf-8", errors="strict")
    except UnicodeDecodeError as exc:
        raise InstallError("Staged dashboard.html is not valid UTF-8.") from exc
    inspector = _CspHtmlInspector()
    inspector.feed(html_text)
    inspector.close()
    if inspector.violations:
        raise InstallError(f"Staged dashboard.html failed CSP check: {', '.join(inspector.violations)}")

    return sorted(extracted_files)


def extract_and_verify_plugin_zip(
    zip_source: Path | bytes,
    staging_dir: Path,
    *,
    expected_version: str,
) -> list[str]:
    """Safely stream-extract a verified release zip into staging_dir and validate required plugin files."""
    staging_root = staging_dir.resolve()
    staging_root.mkdir(parents=True, exist_ok=True)
    file_obj: Path | io.BytesIO = io.BytesIO(zip_source) if isinstance(zip_source, bytes) else zip_source
    try:
        with zipfile.ZipFile(file_obj, "r") as zf:
            return _extract_plugin_zip_stream(zf, staging_root, expected_version=expected_version)
    except InstallError:
        raise
    except (zipfile.BadZipFile, zlib.error, RuntimeError, OSError) as exc:
        raise InstallError(f"Release archive could not be extracted safely: {exc.__class__.__name__}") from exc


def _atomic_copy_file(src: Path, dst: Path) -> None:
    if dst.is_symlink():
        raise InstallError(f"Refusing to overwrite symlink inside target directory: '{dst.name}'.")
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


def _confined_target_path(base_root: Path, rel_posix: str) -> Path:
    safe_rel = _safe_zip_member_path(rel_posix)
    cur = base_root
    for part in safe_rel.split("/"):
        cur = cur / part
        if cur.is_symlink():
            raise InstallError(f"Refusing to traverse symlink inside target directory: {safe_rel!r}")
    resolved = cur.resolve()
    try:
        resolved.relative_to(base_root)
    except ValueError as exc:
        raise InstallError(f"Path escapes target root: {safe_rel!r}") from exc
    return resolved


def _stamp_installer_metadata(staging_dir: Path) -> None:
    """Stamp `install_source = 'github_release_installer'` into staged RELEASE_METADATA.json."""
    meta_path = staging_dir / "RELEASE_METADATA.json"
    if not meta_path.is_file() or meta_path.is_symlink():
        return
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise InstallError("Staged RELEASE_METADATA.json is invalid JSON.") from exc
    if not isinstance(meta, dict):
        raise InstallError("Staged RELEASE_METADATA.json must be a JSON object.")
    meta["install_source"] = INSTALL_SOURCE_RELEASE_INSTALLER
    meta_path.write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")


def _assert_target_dir_ownership(target_dir: Path, *, force: bool) -> None:
    """Refuse overwriting an existing git checkout or non-installer/Marketplace directory unless --force."""
    if force or not target_dir.exists():
        return
    try:
        entries = list(target_dir.iterdir())
    except OSError as exc:
        raise InstallError(f"Could not inspect target directory '{target_dir}': {exc.__class__.__name__}") from exc
    if not entries:
        return
    if (target_dir / ".git").exists():
        raise InstallError(
            f"Target directory '{target_dir}' is a git checkout. "
            "Use `python rebuild.py --pull` to update git clones, or pass `--force` to overwrite."
        )
    meta_path = target_dir / "RELEASE_METADATA.json"
    if meta_path.is_file() and not meta_path.is_symlink():
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            if isinstance(meta, dict) and meta.get("install_source") == INSTALL_SOURCE_RELEASE_INSTALLER:
                return
        except (OSError, ValueError):
            pass
    raise InstallError(
        f"Target directory '{target_dir}' already exists and was not installed by install_plugin.py "
        "(it may be an Antigravity Marketplace or manual install). Pass `--force` to overwrite."
    )


def sync_staged_tree_into_target(
    staging_dir: Path,
    target_dir: Path,
    *,
    rollback_dir: Path,
    failed_rollback_parent: Path | None = None,
) -> tuple[str | None, list[str]]:
    """Apply staged release into target_dir using Windows-safe in-place atomic file replacement."""
    target_dir.mkdir(parents=True, exist_ok=True)
    resolved_target = target_dir.resolve()
    resolved_rollback = rollback_dir.resolve()
    resolved_rollback.mkdir(parents=True, exist_ok=True)
    _stamp_installer_metadata(staging_dir)

    prev_version: str | None = None
    old_managed: set[str] = set()
    old_meta_path = resolved_target / "RELEASE_METADATA.json"
    if old_meta_path.is_file() and not old_meta_path.is_symlink():
        try:
            old_meta = json.loads(old_meta_path.read_text(encoding="utf-8"))
            if isinstance(old_meta, dict):
                prev_version = str(old_meta.get("version") or "").strip() or None
                raw_managed = old_meta.get("managed_files")
                if isinstance(raw_managed, list):
                    for raw_entry in raw_managed:
                        if not isinstance(raw_entry, str):
                            continue
                        try:
                            old_managed.add(_safe_zip_member_path(raw_entry))
                        except InstallError:
                            continue
        except (OSError, ValueError):
            pass
    elif (resolved_target / "plugin.json").is_file():
        try:
            old_manifest = json.loads((resolved_target / "plugin.json").read_text(encoding="utf-8"))
            prev_version = str(old_manifest.get("version") or "").strip() or None if isinstance(old_manifest, dict) else None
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
        existing = _confined_target_path(resolved_target, rel)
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
            dst = _confined_target_path(resolved_target, rel)
            existed = dst.exists()
            _atomic_copy_file(staging_dir / rel, dst)
            if existed:
                overwritten.append(rel)
            else:
                newly_created.append(rel)

        for obsolete in sorted(old_managed - staged_set):
            obs_path = _confined_target_path(resolved_target, obsolete)
            if not obs_path.is_file():
                continue
            same_ci = staged_by_ci.get(obsolete.casefold())
            if same_ci is not None:
                try:
                    if obs_path.samefile(_confined_target_path(resolved_target, same_ci)):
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
                p = _confined_target_path(resolved_target, rel)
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
                    _confined_target_path(resolved_target, rel),
                )
            except Exception as rb_exc:  # noqa: BLE001
                rollback_errors.append(f"restore {rel}: {rb_exc.__class__.__name__}")
        if rollback_errors:
            preserved_note = ""
            if failed_rollback_parent is not None and resolved_rollback.is_dir():
                from datetime import UTC, datetime

                ts = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
                try:
                    preserved_dir = Path(
                        tempfile.mkdtemp(
                            prefix=f"financial-planner-failed-rollback-{ts}-",
                            dir=str(failed_rollback_parent),
                        )
                    )
                    shutil.copytree(resolved_rollback, preserved_dir, dirs_exist_ok=True)
                    preserved_note = f" Original file backups preserved at: {preserved_dir}"
                except (OSError, shutil.Error):
                    preserved_note = " Could not preserve rollback backup directory."
            raise InstallError(
                f"Installation failed ({exc}) and rollback encountered errors: "
                f"{'; '.join(rollback_errors)}.{preserved_note}"
            ) from exc
        raise

    return prev_version, staged_files


def fetch_release_metadata(
    *,
    version: str | None = None,
    fetch_bytes: Callable[..., bytes] = default_fetch_bytes,
) -> dict[str, Any]:
    if version:
        clean = version.strip()
        parsed = parse_semver(clean)
        if parsed is None:
            raise InstallError(f"Invalid release version '{version}'. Expected MAJOR.MINOR.PATCH or vMAJOR.MINOR.PATCH.")
        tag = f"v{parsed[0]}.{parsed[1]}.{parsed[2]}"
        url = f"{GITHUB_API_BASE}/releases/tags/{tag}"
    else:
        url = f"{GITHUB_API_BASE}/releases/latest"

    raw = fetch_bytes(url, allowed_hosts=ALLOWED_API_HOSTS, max_bytes=2 * 1024 * 1024)
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise InstallError("GitHub Releases API returned malformed JSON.") from exc
    if not isinstance(data, dict):
        raise InstallError("Unexpected GitHub Releases API payload.")
    return data


def _find_release_asset_url(release_data: dict[str, Any], filename: str) -> str:
    assets = release_data.get("assets")
    if not isinstance(assets, list):
        raise InstallError("GitHub Release payload contains no assets.")
    for asset in assets:
        if isinstance(asset, dict) and asset.get("name") == filename:
            url = str(asset.get("browser_download_url") or "").strip()
            if url:
                return validate_https_url(url, ALLOWED_DOWNLOAD_HOSTS)
    raise InstallError(f"Release {release_data.get('tag_name')!r} is missing required asset '{filename}'.")


def _check_plugins_json_collision(target_dir: Path, plugins_json_path: Path | None = None) -> str | None:
    cfg_path = plugins_json_path or (Path.home() / ".gemini" / "config" / "plugins.json")
    if not cfg_path.is_file():
        return None
    try:
        data = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None
    entries = data.get("entries") if isinstance(data, dict) else None
    if not isinstance(entries, list):
        return None
    def _same_path(a: Path, b: Path) -> bool:
        if sys.platform == "win32":
            return str(a).casefold() == str(b).casefold()
        return a == b

    resolved_target = target_dir.resolve()
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        raw_path = str(entry.get("path") or "").strip()
        include_only = entry.get("include_only")
        if not raw_path:
            continue
        base = Path(os.path.expanduser(raw_path))
        candidate: Path | None = None
        if isinstance(include_only, list) and PLUGIN_DIR_NAME in include_only:
            candidate = (base / PLUGIN_DIR_NAME).resolve()
        elif include_only is None:
            # Wildcard directory registration: either `base` itself or `base/<PLUGIN_DIR_NAME>` has plugin.json
            if (base / "plugin.json").is_file():
                try:
                    m = json.loads((base / "plugin.json").read_text(encoding="utf-8"))
                    if isinstance(m, dict) and m.get("name") == PLUGIN_DIR_NAME:
                        candidate = base.resolve()
                except (OSError, ValueError):
                    pass
            if candidate is None and (base / PLUGIN_DIR_NAME / "plugin.json").is_file():
                try:
                    m = json.loads((base / PLUGIN_DIR_NAME / "plugin.json").read_text(encoding="utf-8"))
                    if isinstance(m, dict) and m.get("name") == PLUGIN_DIR_NAME:
                        candidate = (base / PLUGIN_DIR_NAME).resolve()
                except (OSError, ValueError):
                    pass
        if candidate is not None and not _same_path(candidate, resolved_target):
            return (
                f"Existing checkout registration found in {cfg_path} pointing to '{candidate}'. "
                "Remove that entry if you want Antigravity to load the release install at "
                f"'{resolved_target}' instead (two plugins sharing the name 'financial-planner' collide)."
            )
    return None


def default_plugin_data_dir() -> Path:
    """Return Antigravity's default persistent `${PLUGIN_DATA}` directory for Financial Planner."""
    return Path.home() / ".gemini" / "antigravity" / "plugin_data" / PLUGIN_DIR_NAME


def _uv_fallback_candidates() -> tuple[Path, ...]:
    home = Path.home()
    if sys.platform == "win32":
        return (
            home / ".local" / "bin" / "uv.exe",
            home / ".cargo" / "bin" / "uv.exe",
        )
    return (
        Path("/opt/homebrew/bin/uv"),
        Path("/usr/local/bin/uv"),
        home / ".local" / "bin" / "uv",
        home / ".cargo" / "bin" / "uv",
    )


def find_uv_binary() -> tuple[str | None, bool]:
    """Locate `uv`, returning `(executable_path, found_on_path)`."""
    on_path = shutil.which("uv")
    if on_path:
        return on_path, True
    for candidate in _uv_fallback_candidates():
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate), False
    return None, False


def _redact_command_output(text: str) -> str:
    return URL_CREDENTIAL_RE.sub(r"\1***@", text).strip()


def _default_venv_runner(
    cmd: Sequence[str],
    cwd: Path,
    env: dict[str, str],
    timeout_seconds: int,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603
        [str(part) for part in cmd],
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        timeout=timeout_seconds,
    )


def prewarm_plugin_venv(
    target_dir: Path,
    data_dir: Path,
    *,
    use_system_uv_index: bool = False,
    uv_bin: str | None = None,
    uv_on_path: bool | None = None,
    runner: Callable[[Sequence[str], Path, dict[str, str], int], subprocess.CompletedProcess[str]] | None = None,
) -> dict[str, Any]:
    """Pre-sync `${PLUGIN_DATA}/venv` with `uv sync --frozen --no-dev` so Antigravity starts instantaneously.

    Never touches `ledger.db`, `profile.yaml`, `imports/`, `backups/`, or OS Keyring secrets.
    Failures return a structured warning rather than rolling back verified plugin files.
    """
    resolved_target = target_dir.expanduser().resolve()
    resolved_data = data_dir.expanduser().resolve()
    server_dir = resolved_target / "server"
    venv_dir = resolved_data / "venv"
    if not ((server_dir / "pyproject.toml").is_file() and (server_dir / "uv.lock").is_file()):
        return {
            "status": "skipped",
            "venv_dir": str(venv_dir),
            "uv_bin": None,
            "uv_on_path": False,
            "warning": "Installed bundle does not contain server/pyproject.toml and server/uv.lock; skipped venv pre-warm.",
        }

    if uv_bin is None:
        resolved_uv, detected_on_path = find_uv_binary()
    else:
        resolved_uv = uv_bin
        detected_on_path = True if uv_on_path is None else uv_on_path

    if not resolved_uv:
        return {
            "status": "skipped",
            "venv_dir": str(venv_dir),
            "uv_bin": None,
            "uv_on_path": False,
            "warning": (
                "`uv` was not found; skipped pre-warming the Python runtime virtualenv. "
                "Install `uv` from https://docs.astral.sh/uv/getting-started/installation/ before launching in Antigravity."
            ),
        }

    run_fn = runner or _default_venv_runner
    env = dict(os.environ)
    env.pop("VIRTUAL_ENV", None)
    env["PYTHONUTF8"] = "1"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["UV_COMPILE_BYTECODE"] = "1"
    env["UV_NO_PROGRESS"] = "1"
    env["UV_PROJECT_ENVIRONMENT"] = str(venv_dir)

    if use_system_uv_index:
        if (resolved_target / ".git").exists():
            return {
                "status": "failed",
                "venv_dir": str(venv_dir),
                "uv_bin": resolved_uv,
                "uv_on_path": detected_on_path,
                "warning": "Refusing `--use-system-uv-index` inside a git checkout so tracked server/uv.lock is never modified.",
            }
        lock_cmd = [resolved_uv, "--directory", str(server_dir), "lock"]
        try:
            lock_res = run_fn(lock_cmd, resolved_target, env, VENV_SYNC_TIMEOUT_SECONDS)
        except (OSError, subprocess.TimeoutExpired) as exc:
            return {
                "status": "failed",
                "venv_dir": str(venv_dir),
                "uv_bin": resolved_uv,
                "uv_on_path": detected_on_path,
                "warning": f"`uv lock` against system uv index failed ({exc.__class__.__name__}).",
            }
        if lock_res.returncode != 0:
            raw_lock_err = (lock_res.stderr or "").strip() or (lock_res.stdout or "").strip()
            detail = _redact_command_output(raw_lock_err)[:300] or f"exit {lock_res.returncode}"
            return {
                "status": "failed",
                "venv_dir": str(venv_dir),
                "uv_bin": resolved_uv,
                "uv_on_path": detected_on_path,
                "warning": f"`uv lock` against system uv index failed ({detail}).",
            }

    sync_cmd = [resolved_uv, "--directory", str(server_dir), "sync", "--frozen", "--no-dev"]
    try:
        sync_res = run_fn(sync_cmd, resolved_target, env, VENV_SYNC_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        return {
            "status": "failed",
            "venv_dir": str(venv_dir),
            "uv_bin": resolved_uv,
            "uv_on_path": detected_on_path,
            "warning": (
                f"Pre-warming `{venv_dir}` timed out after {VENV_SYNC_TIMEOUT_SECONDS}s. "
                "Antigravity will retry syncing on MCP server startup."
            ),
        }
    except OSError as exc:
        return {
            "status": "failed",
            "venv_dir": str(venv_dir),
            "uv_bin": resolved_uv,
            "uv_on_path": detected_on_path,
            "warning": f"Could not execute `{resolved_uv}` to pre-warm `{venv_dir}` ({exc.__class__.__name__}).",
        }

    if sync_res.returncode == 0:
        return {
            "status": "synced",
            "venv_dir": str(venv_dir),
            "uv_bin": resolved_uv,
            "uv_on_path": detected_on_path,
            "warning": None,
        }

    combined = f"{sync_res.stdout}\n{sync_res.stderr}"
    if WINDOWS_LOCK_ERROR_RE.search(combined) and (venv_dir / "pyvenv.cfg").is_file():
        fb_cmd = [*sync_cmd, "--inexact", "--no-install-project"]
        try:
            fb_res = run_fn(fb_cmd, resolved_target, env, VENV_SYNC_TIMEOUT_SECONDS)
        except (OSError, subprocess.TimeoutExpired) as exc:
            return {
                "status": "failed",
                "venv_dir": str(venv_dir),
                "uv_bin": resolved_uv,
                "uv_on_path": detected_on_path,
                "warning": (
                    f"Windows file lock prevented replacing the running launcher, and fallback dependency sync "
                    f"failed ({exc.__class__.__name__}). Close or disable Financial Planner in Antigravity and restart."
                ),
            }
        if fb_res.returncode == 0:
            return {
                "status": "synced_deps_only",
                "venv_dir": str(venv_dir),
                "uv_bin": resolved_uv,
                "uv_on_path": detected_on_path,
                "warning": (
                    "Third-party dependencies were synced into the runtime virtualenv, while the running MCP server "
                    "held a lock on the launcher executable. Restart 'financial-planner_planner' in Antigravity to finish."
                ),
            }
        raw_fb_err = (fb_res.stderr or "").strip() or (fb_res.stdout or "").strip()
        fb_detail = _redact_command_output(raw_fb_err)[:300] or f"exit {fb_res.returncode}"
        return {
            "status": "failed",
            "venv_dir": str(venv_dir),
            "uv_bin": resolved_uv,
            "uv_on_path": detected_on_path,
            "warning": (
                f"Windows file lock prevented replacing the running launcher, and fallback dependency sync "
                f"failed ({fb_detail}). Close or disable Financial Planner in Antigravity and restart."
            ),
        }

    raw_err = (sync_res.stderr or "").strip() or (sync_res.stdout or "").strip()
    detail = _redact_command_output(raw_err)[:300] or f"exit {sync_res.returncode}"
    mirror_hint = (
        " If a corporate firewall blocks files.pythonhosted.org and requires your configured uv mirror, "
        "re-run with `--use-system-uv-index`."
        if not use_system_uv_index
        else ""
    )
    return {
        "status": "failed",
        "venv_dir": str(venv_dir),
        "uv_bin": resolved_uv,
        "uv_on_path": detected_on_path,
        "warning": (
            f"Could not pre-warm `{venv_dir}` ({detail}). "
            f"Plugin files were installed successfully, and Antigravity will retry syncing on startup.{mirror_hint}"
        ),
    }


def install_from_release(
    *,
    target_dir: Path,
    version: str | None = None,
    check_only: bool = False,
    dry_run: bool = False,
    force: bool = False,
    fetch_bytes: Callable[..., bytes] = default_fetch_bytes,
    plugins_json_path: Path | None = None,
    data_dir: Path | None = None,
    skip_venv_sync: bool = False,
    use_system_uv_index: bool = False,
    venv_runner: Callable[[Sequence[str], Path, dict[str, str], int], subprocess.CompletedProcess[str]] | None = None,
) -> dict[str, Any]:
    """Install or update Financial Planner from a SHA-256-verified GitHub Release."""
    release_data = fetch_release_metadata(version=version, fetch_bytes=fetch_bytes)
    tag = str(release_data.get("tag_name") or "").strip()
    parsed = parse_semver(tag)
    if parsed is None:
        raise InstallError(f"Release tag '{tag}' is not valid semver (vMAJOR.MINOR.PATCH).")
    target_ver = f"{parsed[0]}.{parsed[1]}.{parsed[2]}"

    installed_ver: str | None = None
    manifest_path = target_dir / "plugin.json"
    if manifest_path.is_file():
        try:
            loaded_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            installed_ver = str(loaded_manifest.get("version") or "").strip() or None if isinstance(loaded_manifest, dict) else None
        except (OSError, ValueError):
            installed_ver = None

    zip_name = f"financial-planner-{tag}-plugin.zip"
    zip_url = _find_release_asset_url(release_data, zip_name)
    sums_url = _find_release_asset_url(release_data, "SHA256SUMS.txt")
    collision_warning = _check_plugins_json_collision(target_dir, plugins_json_path=plugins_json_path)

    if check_only or dry_run:
        return {
            "status": "check_only" if check_only else "dry_run",
            "installed_version": installed_ver,
            "target_version": target_ver,
            "tag": tag,
            "target_dir": str(target_dir),
            "zip_url": zip_url,
            "collision_warning": collision_warning,
        }

    _assert_target_dir_ownership(target_dir, force=force)

    sums_bytes = fetch_bytes(sums_url, allowed_hosts=ALLOWED_DOWNLOAD_HOSTS, max_bytes=256 * 1024)
    try:
        sums_text = sums_bytes.decode("utf-8", errors="strict")
    except UnicodeDecodeError as exc:
        raise InstallError(f"SHA256SUMS.txt for {tag} is not valid UTF-8.") from exc
    sums = parse_sha256sums(sums_text)
    expected_sha = sums.get(zip_name)
    if not expected_sha:
        raise InstallError(f"SHA256SUMS.txt for {tag} does not contain an entry for '{zip_name}'.")

    zip_bytes = fetch_bytes(zip_url, allowed_hosts=ALLOWED_DOWNLOAD_HOSTS, max_bytes=MAX_DOWNLOAD_BYTES)
    actual_sha = hashlib.sha256(zip_bytes).hexdigest()
    if not hmac.compare_digest(actual_sha, expected_sha):
        raise InstallError(
            f"SHA-256 checksum mismatch for '{zip_name}': expected {expected_sha}, got {actual_sha}."
        )

    with tempfile.TemporaryDirectory(prefix="fp-install-") as tmp_root_str:
        tmp_root = Path(tmp_root_str)
        staging_dir = tmp_root / "staging"
        rollback_dir = tmp_root / "rollback"
        extract_and_verify_plugin_zip(zip_bytes, staging_dir, expected_version=target_ver)
        try:
            prev_ver, files = sync_staged_tree_into_target(
                staging_dir,
                target_dir,
                rollback_dir=rollback_dir,
                failed_rollback_parent=Path(tempfile.gettempdir()),
            )
        except InstallError:
            raise
        except OSError as exc:
            raise InstallError(f"Could not write installed plugin files safely: {exc.__class__.__name__}") from exc

    result: dict[str, Any] = {
        "status": "installed" if prev_ver is None else "updated",
        "previous_version": prev_ver,
        "installed_version": target_ver,
        "tag": tag,
        "target_dir": str(target_dir),
        "file_count": len(files),
        "sha256": actual_sha,
        "collision_warning": collision_warning,
    }
    if data_dir is not None and not skip_venv_sync:
        result["venv_sync"] = prewarm_plugin_venv(
            target_dir,
            data_dir,
            use_system_uv_index=use_system_uv_index,
            runner=venv_runner,
        )
    return result


def main(argv: list[str] | None = None) -> int:
    if sys.version_info < MIN_PYTHON:
        sys.stderr.write(
            f"[ERROR] Python {MIN_PYTHON[0]}.{MIN_PYTHON[1]}+ is required to run install_plugin.py "
            f"(detected {sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}).\n"
        )
        return 1
    parser = argparse.ArgumentParser(
        description="Install or update Financial Planner from GitHub Releases (zero Node.js / zero git required)."
    )
    parser.add_argument(
        "--version",
        type=str,
        default=None,
        help="Optional release version or tag (e.g. v0.2.0). Defaults to latest GitHub Release.",
    )
    parser.add_argument(
        "--target-dir",
        type=Path,
        default=Path.home() / ".gemini" / "config" / "plugins" / PLUGIN_DIR_NAME,
        help="Destination Antigravity plugin directory (default: ~/.gemini/config/plugins/financial-planner).",
    )
    parser.add_argument(
        "--data-dir",
        type=Path,
        default=default_plugin_data_dir(),
        help="Antigravity plugin data directory whose `venv/` runtime will be pre-warmed (default: ~/.gemini/antigravity/plugin_data/financial-planner).",
    )
    parser.add_argument(
        "--skip-venv-sync",
        action="store_true",
        help="Skip pre-warming `${PLUGIN_DATA}/venv` with `uv sync --frozen --no-dev` after installing.",
    )
    parser.add_argument(
        "--use-system-uv-index",
        action="store_true",
        help="Re-lock the installed plugin copy (outside git) against your configured uv.toml index for firewalled enterprise mirrors that block files.pythonhosted.org.",
    )
    parser.add_argument(
        "--check-only",
        action="store_true",
        help="Check installed version against latest GitHub Release without writing.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Resolve release assets and print what would be installed without writing.",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Allow overwriting an existing non-installer or git directory at --target-dir.",
    )
    args = parser.parse_args(argv)

    uv_bin, uv_on_path = find_uv_binary()
    if not uv_bin:
        sys.stderr.write(
            "[WARN] `uv` was not found on PATH. Financial Planner requires `uv` to run its local Python MCP server.\n"
            "       Install uv from https://docs.astral.sh/uv/getting-started/installation/\n"
        )
    elif not uv_on_path:
        uv_parent = str(Path(uv_bin).parent)
        sys.stderr.write(
            f"[WARN] Found `uv` at '{uv_bin}', but '{uv_parent}' is not on PATH.\n"
            "       Add that directory to your shell/system PATH so Antigravity can launch the MCP server.\n"
        )
    if not shutil.which("python"):
        sys.stderr.write(
            "[WARN] `python` was not found on PATH. Antigravity's `hooks.json` invokes `python hooks/readonly_guard.py`.\n"
        )

    try:
        res = install_from_release(
            target_dir=args.target_dir,
            version=args.version,
            check_only=args.check_only,
            dry_run=args.dry_run,
            force=args.force,
            data_dir=args.data_dir,
            skip_venv_sync=args.skip_venv_sync,
            use_system_uv_index=args.use_system_uv_index,
        )
    except InstallError as exc:
        sys.stderr.write(f"[ERROR] {exc}\n")
        return 1

    if res["status"] in {"check_only", "dry_run"}:
        print(
            f"[{res['status'].upper()}] Installed: {res['installed_version'] or 'none'} | "
            f"Target release: {res['tag']} -> {res['target_dir']}"
        )
    else:
        verb = "Updated" if res["status"] == "updated" else "Installed"
        prev = f" (from v{res['previous_version']})" if res.get("previous_version") else ""
        print(
            f"[OK] {verb} Financial Planner {res['tag']}{prev} into {res['target_dir']} "
            f"({res['file_count']} files, sha256={res['sha256'][:12]}...)"
        )
        venv_sync = res.get("venv_sync")
        if isinstance(venv_sync, dict):
            vs_status = venv_sync.get("status")
            if vs_status == "synced":
                print(f"[OK] Pre-warmed runtime Python virtualenv at {venv_sync['venv_dir']}")
            elif venv_sync.get("warning"):
                print(f"[WARN] {venv_sync['warning']}")
        print(
            "Next step: Restart 'financial-planner_planner' in Antigravity MCP Servers settings "
            "(or reload Antigravity) to activate the new version."
        )

    if res.get("collision_warning"):
        print(f"[WARN] {res['collision_warning']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
