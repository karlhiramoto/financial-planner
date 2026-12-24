"""Pure-stdlib shared release, CSP HTML verification, archive safety, and zero-leak helpers.

Leaf module: must ONLY import Python stdlib (zero third-party packages and zero sibling
``financial_planner`` imports) so ``updater.py``, ``rebuild.py``, ``scripts/build_release_bundle.py``,
and ``server/tests/test_zero_leak.py`` can all import it safely even before ``.venv`` exists.

``scripts/install_plugin.py`` remains a standalone single-file script for GitHub Releases and is
locked in sync with this module via ``server/tests/test_release_common_parity.py``.
"""

from __future__ import annotations

import io
import json
import os
import posixpath
import re
import shutil
import stat
import sys
import tempfile
import threading
import time
import zipfile
import zlib
from collections.abc import Callable
from datetime import datetime, timezone  # noqa: UP017 - keep Python 3.9 import-safe for rebuild.py
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import unquote

GITHUB_REPO_OWNER = "karlhiramoto"
GITHUB_REPO_NAME = "financial-planner"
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
INSTALL_SOURCE_RELEASE_INSTALLER = "github_release_installer"

SEMVER_RE = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)$")
SHA256_LINE_RE = re.compile(r"^([0-9a-fA-F]{64})\s+\*?(.+)$")
CONTROL_OR_WS_RE = re.compile(r"[\x00-\x20\x7f\\]")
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

MAX_API_RESPONSE_BYTES = 1 * 1024 * 1024
MAX_CHECKSUMS_BYTES = 256 * 1024
MAX_DOWNLOAD_BYTES = 20 * 1024 * 1024
MAX_ZIP_FILES = 500
MAX_ZIP_SINGLE_FILE_BYTES = 10 * 1024 * 1024
MAX_ZIP_TOTAL_BYTES = 25 * 1024 * 1024
MAX_REDIRECTS = 5
ZIP_CHUNK_BYTES = 65536

ZERO_LEAK_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("Private key block", re.compile(r"-----BEGIN (?:RSA |EC |DSA |OPENSSH |ENCRYPTED )?PRIVATE KEY-----")),
    ("SimpleFIN live credential URL", re.compile(r"https://[^/\s:]+:[^/\s@]+@bridge\.simplefin\.org")),
    ("OAuth/API bearer token", re.compile(r"\b(?:ya29\.[A-Za-z0-9_-]{20,}|ghp_[A-Za-z0-9]{20,}|AIza[A-Za-z0-9_-]{30,})\b")),
    ("JWT token", re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b")),
    ("Cloud/LLM API key", re.compile(r"\b(?:AKIA[0-9A-Z]{16}|sk-(?:ant-|proj-)?[A-Za-z0-9_-]{20,})\b")),
    (
        "Plaid live production access token",
        re.compile(r"\baccess-production-[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b"),
    ),
    ("Personal Gmail address", re.compile(r"[a-zA-Z0-9._%+-]+@gmail\.com")),
    ("Live Google Sheet URL with real ID", re.compile(r"docs\.google\.com/spreadsheets/d/[A-Za-z0-9_-]{25,}")),
    (
        "Live Google Drive folder/file URL with real ID",
        re.compile(r"drive\.google\.com/(?:drive/folders|file/d)/(?!DEMO_)[A-Za-z0-9_-]{25,}"),
    ),
    (
        "Personal OS user home path",
        re.compile(r"(?:[A-Za-z]:[/\\]{1,2}Users[/\\]{1,2}|/Users/|/home/)(?!your-user|example|runner|user\b)[a-zA-Z0-9._-]+"),
    ),
)


class ReleaseError(RuntimeError):
    """Default error raised by shared release helpers when no custom error class is supplied."""


class CspHtmlInspector(HTMLParser):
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


def parse_semver(raw: str | None) -> tuple[int, int, int] | None:
    """Parse strict MAJOR.MINOR.PATCH (optional single leading 'v'); returns None on pre-release or malformed text."""
    if not isinstance(raw, str):
        return None
    m = SEMVER_RE.match(raw.strip())
    if not m:
        return None
    return (int(m.group(1)), int(m.group(2)), int(m.group(3)))


def canonical_version(raw: str | None) -> str | None:
    parsed = parse_semver(raw)
    if parsed is None:
        return None
    return f"{parsed[0]}.{parsed[1]}.{parsed[2]}"


def has_dot_segment(path: str) -> bool:
    for candidate in (path, unquote(path)):
        if "\\" in candidate or "\x00" in candidate:
            return True
        if any(seg in {".", ".."} for seg in candidate.split("/")):
            return True
    return False


def parse_sha256sums(text: str, *, error_cls: type[Exception] = ReleaseError) -> dict[str, str]:
    """Parse ``SHA256SUMS.txt`` strictly: bare filenames (or ``./<name>``) only, rejecting conflicting duplicates."""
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
            raise error_cls(f"SHA256SUMS.txt contains conflicting checksums for '{raw_name}'.")
        sums[raw_name] = digest
    return sums


def safe_zip_member_path(name: str, *, error_cls: type[Exception] = ReleaseError) -> str:
    if not name or "\x00" in name:
        raise error_cls(f"Unsafe archive member name: {name!r}")
    normalized = name.replace("\\", "/")
    if normalized.startswith("/") or re.match(r"^[A-Za-z]:", normalized):
        raise error_cls(f"Absolute path in archive is forbidden: {name!r}")
    clean = posixpath.normpath(normalized)
    if clean in {".", ".."} or clean.startswith("../") or "/../" in f"/{clean}/":
        raise error_cls(f"Path traversal in archive is forbidden: {name!r}")
    for seg in clean.split("/"):
        if not seg or seg in {".", ".."} or seg.endswith((".", " ")) or WINDOWS_FORBIDDEN_CHARS_RE.search(seg):
            raise error_cls(f"Unsafe path segment in archive: {name!r}")
        stem = seg.split(".", 1)[0].rstrip(" ").upper()
        if stem in WINDOWS_RESERVED_NAMES:
            raise error_cls(f"Windows reserved filename in archive is forbidden: {name!r}")
    return clean


def verify_dashboard_html_bytes(
    raw: bytes,
    *,
    label: str = "Downloaded dashboard.html",
    max_bytes: int = MAX_ZIP_SINGLE_FILE_BYTES,
    error_cls: type[Exception] = ReleaseError,
) -> str:
    """Validate single-file dashboard HTML bytes for non-emptiness, size cap, UTF-8, and strict CSP."""
    if not raw:
        raise error_cls(f"{label} is empty.")
    if len(raw) >= max_bytes:
        limit_str = f"{max_bytes // (1024 * 1024)} MiB" if max_bytes >= 1024 * 1024 else f"{max_bytes} bytes"
        raise error_cls(f"{label} exceeds Antigravity's {limit_str} limit.")
    try:
        text = raw.decode("utf-8", errors="strict")
    except UnicodeDecodeError as exc:
        raise error_cls(f"{label} is not valid UTF-8.") from exc
    inspector = CspHtmlInspector()
    inspector.feed(text)
    inspector.close()
    if inspector.violations:
        raise error_cls(f"{label} failed CSP check: {', '.join(inspector.violations)}")
    return text


def read_plugin_manifest_version(plugin_root: Path, *, default: str = "") -> str:
    """Read ``version`` from ``<plugin_root>/plugin.json`` (returning ``default`` if missing/unreadable)."""
    manifest_path = plugin_root / "plugin.json"
    if manifest_path.is_file():
        try:
            data = json.loads(manifest_path.read_text(encoding="utf-8"))
            ver = str(data.get("version") or "").strip() if isinstance(data, dict) else ""
            if ver:
                return ver
        except (OSError, ValueError):
            pass
    return default


def confined_target_path(
    base_root: Path,
    rel_posix: str,
    *,
    error_cls: type[Exception] = ReleaseError,
) -> Path:
    """Resolve ``base_root / rel_posix``, ensuring no parent/leaf symlink escapes ``base_root``."""
    resolved_base = base_root.resolve()
    safe_rel = safe_zip_member_path(rel_posix, error_cls=error_cls)
    cur = resolved_base
    for part in safe_rel.split("/"):
        cur = cur / part
        if cur.is_symlink():
            raise error_cls(f"Refusing to traverse symlink inside target directory: {safe_rel!r}")
    resolved = cur.resolve()
    try:
        resolved.relative_to(resolved_base)
    except ValueError as exc:
        raise error_cls(f"Path escapes target root: {safe_rel!r}") from exc
    return resolved


def stamp_installer_metadata(staging_dir: Path, *, error_cls: type[Exception] = ReleaseError) -> None:
    """Stamp ``install_source = 'github_release_installer'`` into staged ``RELEASE_METADATA.json``."""
    meta_path = staging_dir / "RELEASE_METADATA.json"
    if not meta_path.is_file() or meta_path.is_symlink():
        return
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise error_cls("Staged RELEASE_METADATA.json is invalid JSON.") from exc
    if not isinstance(meta, dict):
        raise error_cls("Staged RELEASE_METADATA.json must be a JSON object.")
    meta["install_source"] = INSTALL_SOURCE_RELEASE_INSTALLER
    meta_path.write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8", newline="\n")


def _atomic_copy_internal(src: Path, dst: Path, *, error_cls: type[Exception] = ReleaseError) -> None:
    if dst.is_symlink():
        raise error_cls(f"Refusing to overwrite symlink inside plugin directory: '{dst.name}'.")
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.parent / f".{dst.name}.{os.getpid()}.{threading.get_ident()}.tmp"
    try:
        shutil.copyfile(src, tmp)
        if sys.platform != "win32":
            try:
                shutil.copymode(src, tmp)
            except OSError:
                pass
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


def extract_plugin_zip_stream(
    zf: zipfile.ZipFile,
    staging_root: Path,
    *,
    expected_version: str,
    max_files: int = MAX_ZIP_FILES,
    max_single_file_bytes: int = MAX_ZIP_SINGLE_FILE_BYTES,
    max_total_bytes: int = MAX_ZIP_TOTAL_BYTES,
    error_cls: type[Exception] = ReleaseError,
) -> list[str]:
    staging_root = staging_root.resolve()
    infos = zf.infolist()
    if len(infos) > max_files:
        raise error_cls(f"Release zip has {len(infos)} entries (max {max_files}).")

    extracted: list[str] = []
    seen_ci: set[str] = set()
    total_actual_bytes = 0

    for info in infos:
        file_type = (info.external_attr >> 16) & 0o170000
        if stat.S_ISLNK(file_type):
            raise error_cls(f"Symlink entry inside release zip is forbidden: {info.filename!r}")
        if file_type != 0 and not (stat.S_ISREG(file_type) or stat.S_ISDIR(file_type)):
            raise error_cls(f"Non-regular file entry inside release zip is forbidden: {info.filename!r}")
        if info.is_dir():
            continue

        rel_posix = safe_zip_member_path(info.filename, error_cls=error_cls)
        ci_key = rel_posix.casefold()
        if ci_key in seen_ci:
            raise error_cls(f"Duplicate or case-colliding zip entry is forbidden: {rel_posix!r}")
        seen_ci.add(ci_key)

        if info.file_size > max_single_file_bytes:
            raise error_cls(f"Zip entry '{rel_posix}' exceeds single-file size limit.")

        dest = (staging_root / rel_posix).resolve()
        try:
            dest.relative_to(staging_root)
        except ValueError as exc:
            raise error_cls(f"Zip entry escapes staging directory: {rel_posix!r}") from exc

        dest.parent.mkdir(parents=True, exist_ok=True)
        member_bytes = 0
        with zf.open(info, "r") as src_stream, dest.open("wb") as out_stream:
            while True:
                chunk = src_stream.read(ZIP_CHUNK_BYTES)
                if not chunk:
                    break
                member_bytes += len(chunk)
                total_actual_bytes += len(chunk)
                if member_bytes > max_single_file_bytes:
                    raise error_cls(f"Zip entry '{rel_posix}' actual size exceeds single-file limit.")
                if total_actual_bytes > max_total_bytes:
                    raise error_cls(f"Release zip exceeds {max_total_bytes} byte uncompressed limit.")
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
        raise error_cls(f"Staged release is missing required files: {', '.join(missing)}")

    # Conditional check keeps legacy releases (e.g. v1.2.1) valid while requiring
    # `scripts/launch_mcp.py` whenever staged `mcp_config.json` references it.
    try:
        mcp_cfg = json.loads((staging_root / "mcp_config.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise error_cls("Staged mcp_config.json is invalid JSON.") from exc
    if not isinstance(mcp_cfg, dict):
        raise error_cls("Staged mcp_config.json must be a JSON object.")
    if "mcpServers" in mcp_cfg:
        servers = mcp_cfg["mcpServers"]
        if not isinstance(servers, dict):
            raise error_cls("Staged mcp_config.json 'mcpServers' must be a JSON object.")
        references_launcher = False
        for srv_name, srv in servers.items():
            if not isinstance(srv, dict):
                raise error_cls(f"Staged mcp_config.json server '{srv_name}' must be a JSON object.")
            candidates: list[str] = []
            if "command" in srv:
                if not isinstance(srv["command"], str):
                    raise error_cls(f"Staged mcp_config.json server '{srv_name}' command must be a string.")
                candidates.append(srv["command"])
            if "args" in srv:
                srv_args = srv["args"]
                if not isinstance(srv_args, list) or not all(isinstance(arg, str) for arg in srv_args):
                    raise error_cls(f"Staged mcp_config.json server '{srv_name}' args must be a list of strings.")
                candidates.extend(srv_args)
            if any(
                "scripts/launch_mcp.py" in posixpath.normpath(val.replace("\\", "/")).casefold()
                for val in candidates
            ):
                references_launcher = True
                break
        if references_launcher:
            launcher_path = confined_target_path(staging_root, "scripts/launch_mcp.py", error_cls=error_cls)
            if not launcher_path.is_file():
                raise error_cls(
                    "Staged release references scripts/launch_mcp.py in mcp_config.json, "
                    "but scripts/launch_mcp.py is missing or not a regular file."
                )
            if "_data_dir.py" in launcher_path.read_text(encoding="utf-8", errors="ignore"):
                data_dir_mod_path = confined_target_path(
                    staging_root, "server/src/financial_planner/_data_dir.py", error_cls=error_cls
                )
                if not data_dir_mod_path.is_file():
                    raise error_cls(
                        "Staged scripts/launch_mcp.py requires server/src/financial_planner/_data_dir.py, "
                        "but it is missing or not a regular file."
                    )

    try:
        manifest = json.loads((staging_root / "plugin.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise error_cls("Staged plugin.json is invalid JSON.") from exc
    if not isinstance(manifest, dict):
        raise error_cls("Staged plugin.json must be a JSON object.")
    staged_ver = str(manifest.get("version") or "").strip()
    expected_clean = canonical_version(expected_version) or expected_version.removeprefix("v")
    if staged_ver != expected_clean:
        raise error_cls(
            f"Staged plugin.json version ({staged_ver!r}) does not match expected version ({expected_clean!r})."
        )

    verify_dashboard_html_bytes((staging_root / UI_BUNDLE_REL).read_bytes(), error_cls=error_cls)
    return sorted(extracted)


def extract_and_verify_plugin_zip(
    zip_source: Path | bytes,
    staging_dir: Path,
    *,
    expected_version: str,
    max_files: int = MAX_ZIP_FILES,
    max_single_file_bytes: int = MAX_ZIP_SINGLE_FILE_BYTES,
    max_total_bytes: int = MAX_ZIP_TOTAL_BYTES,
    error_cls: type[Exception] = ReleaseError,
) -> list[str]:
    """Safely stream-extract a release zip (from Path or in-memory bytes) and validate required artifacts."""
    staging_root = staging_dir.resolve()
    staging_root.mkdir(parents=True, exist_ok=True)
    file_obj: Path | io.BytesIO = io.BytesIO(zip_source) if isinstance(zip_source, bytes) else zip_source
    try:
        with zipfile.ZipFile(file_obj, "r") as zf:
            return extract_plugin_zip_stream(
                zf,
                staging_root,
                expected_version=expected_version,
                max_files=max_files,
                max_single_file_bytes=max_single_file_bytes,
                max_total_bytes=max_total_bytes,
                error_cls=error_cls,
            )
    except error_cls:
        raise
    except (zipfile.BadZipFile, zlib.error, RuntimeError, OSError) as exc:
        raise error_cls(f"Release archive could not be extracted safely: {exc.__class__.__name__}") from exc


def sync_staged_tree_into_target(
    staging_dir: Path,
    plugin_root: Path,
    *,
    rollback_dir: Path,
    failed_rollback_parent: Path | None = None,
    copy_file: Callable[[Path, Path], None] | None = None,
    error_cls: type[Exception] = ReleaseError,
) -> int:
    """Apply staged files into ``plugin_root`` with strict path confinement, rollback, and Windows cwd-lock safety."""
    copy_fn = copy_file or (lambda src, dst: _atomic_copy_internal(src, dst, error_cls=error_cls))
    resolved_root = plugin_root.resolve()
    resolved_rollback = rollback_dir.resolve()
    resolved_rollback.mkdir(parents=True, exist_ok=True)
    stamp_installer_metadata(staging_dir, error_cls=error_cls)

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
                        old_managed.add(safe_zip_member_path(raw_entry, error_cls=error_cls))
                    except error_cls:
                        continue
        except (OSError, ValueError):
            pass

    staged_files = sorted(
        safe_zip_member_path(p.relative_to(staging_dir).as_posix(), error_cls=error_cls)
        for p in staging_dir.rglob("*")
        if p.is_file()
    )
    staged_set = set(staged_files)

    backed_up_set: set[str] = set()
    for rel in sorted(staged_set | old_managed):
        existing = confined_target_path(resolved_root, rel, error_cls=error_cls)
        if existing.is_file():
            backup_dst = confined_target_path(resolved_rollback, rel, error_cls=error_cls)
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
            dst = confined_target_path(resolved_root, rel, error_cls=error_cls)
            existed = dst.exists()
            copy_fn(staging_dir / rel, dst)
            if existed:
                overwritten.append(rel)
            else:
                newly_created.append(rel)

        for obsolete in sorted(old_managed - staged_set):
            obs_path = confined_target_path(resolved_root, obsolete, error_cls=error_cls)
            if not obs_path.is_file():
                continue
            same_ci = staged_by_ci.get(obsolete.casefold())
            if same_ci is not None:
                try:
                    if obs_path.samefile(confined_target_path(resolved_root, same_ci, error_cls=error_cls)):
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
                p = confined_target_path(resolved_root, rel, error_cls=error_cls)
                if p.is_file():
                    p.unlink()
            except Exception as rb_exc:  # noqa: BLE001
                rollback_errors.append(f"cleanup {rel}: {rb_exc.__class__.__name__}")
        for rel in overwritten:
            if rel not in backed_up_set:
                continue
            try:
                copy_fn(
                    confined_target_path(resolved_rollback, rel, error_cls=error_cls),
                    confined_target_path(resolved_root, rel, error_cls=error_cls),
                )
            except Exception as rb_exc:  # noqa: BLE001
                rollback_errors.append(f"restore {rel}: {rb_exc.__class__.__name__}")
        if rollback_errors:
            preserved_note = ""
            if failed_rollback_parent is not None and resolved_rollback.is_dir():
                ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")  # noqa: UP017
                try:
                    preserved_dir = Path(
                        tempfile.mkdtemp(prefix=f"failed-rollback-{ts}-", dir=str(failed_rollback_parent))
                    )
                    shutil.copytree(resolved_rollback, preserved_dir, dirs_exist_ok=True)
                    preserved_note = f" Original file backups preserved at: {preserved_dir}"
                except (OSError, shutil.Error):
                    preserved_note = " Could not preserve rollback backup directory."
            raise error_cls(
                f"Plugin update failed ({exc}) and rollback encountered errors: "
                f"{'; '.join(rollback_errors)}.{preserved_note}"
            ) from exc
        raise

    return len(staged_files)
