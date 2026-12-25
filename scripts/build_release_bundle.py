#!/usr/bin/env python3
# /// script
# requires-python = ">=3.12"
# dependencies = []
# ///
"""Build a self-contained, zero-Node.js Antigravity plugin release bundle.

Produces verified release artifacts inside `--output-dir` (default: `release-dist/`):
  1. `financial-planner-vX.Y.Z-plugin.zip` — Self-contained Antigravity plugin zip
     including the pre-built single-file MCP App (`server/src/financial_planner/ui_dist/dashboard.html`)
     and `RELEASE_METADATA.json` (with `managed_files` manifest for clean future updates).
  2. `financial-planner-vX.Y.Z.mcpb` — Claude Desktop extension: the same files plus a generated
     `manifest.json` that starts the server with `--host-mode claude-desktop`.
  3. `dashboard-vX.Y.Z.html` — Standalone pre-built single-file MCP App HTML bundle.
  4. `install_plugin.py` — Standalone zero-Node installer copied from `scripts/install_plugin.py`.
  5. `SHA256SUMS.txt` — Standard SHA-256 manifest covering all published release artifacts.

Uses Python 3.12+ standard library only so it runs anywhere without extra dependencies.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import subprocess
import sys
import zipfile
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

_SERVER_SRC = str(Path(__file__).resolve().parents[1] / "server" / "src")
if _SERVER_SRC not in sys.path:
    sys.path.insert(0, _SERVER_SRC)

from financial_planner._release_common import (  # noqa: E402
    MAX_DOWNLOAD_BYTES as MAX_DOWNLOAD_BYTES,
)
from financial_planner._release_common import (  # noqa: E402
    MAX_ZIP_FILES as MAX_ZIP_FILES,
)
from financial_planner._release_common import (  # noqa: E402
    MAX_ZIP_SINGLE_FILE_BYTES as MAX_ZIP_SINGLE_FILE_BYTES,
)
from financial_planner._release_common import (  # noqa: E402
    MAX_ZIP_TOTAL_BYTES as MAX_ZIP_TOTAL_BYTES,
)
from financial_planner._release_common import (  # noqa: E402
    SEMVER_RE as SEMVER_RE,
)
from financial_planner._release_common import (  # noqa: E402
    UI_BUNDLE_REL as UI_BUNDLE_REL,
)
from financial_planner._release_common import (  # noqa: E402
    ZERO_LEAK_PATTERNS as ZERO_LEAK_PATTERNS,
)
from financial_planner._release_common import (  # noqa: E402, F401
    CspHtmlInspector as _CspHtmlInspector,
)
from financial_planner._release_common import (  # noqa: E402
    safe_zip_member_path as _safe_zip_member_path,
)
from financial_planner._release_common import (  # noqa: E402
    verify_dashboard_html_bytes as _verify_dashboard_html_bytes,
)

UI_BUNDLE_SOFT_LIMIT_BYTES = 2 * 1024 * 1024
UI_BUNDLE_HARD_LIMIT_BYTES = 10 * 1024 * 1024
FIXED_ZIP_TIMESTAMP = (2026, 1, 1, 0, 0, 0)

# Strictly allowlisted runtime files/trees packaged into the release plugin zip.
# Deliberately excludes `.git/`, `ui/`, `node_modules/`, `server/.venv/`, `server/tests/`,
# `design/`, `.github/`, `AGENTS.md` (avoids root AGENTS.md warning in `agy plugin validate`),
# and all private data/credential extensions.
INCLUDED_ROOT_FILES: tuple[str, ...] = (
    "plugin.json",
    "mcp_config.json",
    "hooks.json",
    "README.md",
    "LICENSE",
)

INCLUDED_STATIC_FILES: tuple[str, ...] = (
    "assets/logo.svg",
    "rules/AGENTS.md",
    "hooks/readonly_guard.py",
    "hooks/session_rules.py",
    "scripts/launch_mcp.py",
    "server/pyproject.toml",
    "server/uv.lock",
)

INCLUDED_TREES: tuple[str, ...] = (
    "skills",
    "server/src/financial_planner",
)

# Strictly allowlisted binary media asset trees packaged alongside README.md (so Antigravity's
# Plugins Manager view renders README screenshots offline without `failed to stat` errors).
INCLUDED_OPTIONAL_ASSET_TREES: tuple[tuple[str, frozenset[str]], ...] = (
    ("assets/screenshots", frozenset({".png"})),
)
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"

README_LOCAL_ASSET_RE = re.compile(
    r"""(?:src|href)\s*=\s*(["'])(?:\./)?(assets/[^"'#?]+)(?:[#?][^"']*)?\1"""
    r"""|!?\[[^\]]*\]\(\s*(?:\./)?(assets/[^)#?\s]+)(?:[#?][^)\s]*)?(?:\s+[^)]*)?\)""",
    re.IGNORECASE,
)

# Explicit extension allowlist for files inside INCLUDED_TREES (prevents accidental packaging
# of `.csv`, `.xlsx`, `.zip`, `.log`, `.bak`, `.pdf`, `.db`, `.pyc`, etc.).
ALLOWED_TREE_EXTENSIONS: frozenset[str] = frozenset(
    {".py", ".md", ".sql", ".html", ".json", ".yaml", ".yml"}
)

EXCLUDED_DIR_NAMES: frozenset[str] = frozenset(
    {
        "__pycache__",
        ".pytest_cache",
        ".ruff_cache",
        ".mypy_cache",
        ".hypothesis",
        ".venv",
        ".git",
        "node_modules",
    }
)

FORBIDDEN_FILENAMES: frozenset[str] = frozenset(
    {
        "ledger.db",
        "demo_ledger.db",
        "profile.yaml",
        "profile.yml",
        "credentials.json",
        "credentials.enc",
        "token.json",
        "secrets.json",
        ".env",
        ".DS_Store",
        "Thumbs.db",
    }
)

class ReleaseBundleError(RuntimeError):
    """Raised when release packaging or validation fails."""


@dataclass(frozen=True)
class ReleaseBuildResult:
    version: str
    tag: str
    zip_path: Path
    mcpb_path: Path
    dashboard_path: Path
    checksums_path: Path
    zip_sha256: str
    dashboard_sha256: str
    file_count: int
    metadata: dict[str, Any]


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _parse_pyproject_version(pyproject_path: Path) -> str:
    import tomllib

    try:
        data = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise ReleaseBundleError(f"Could not parse {pyproject_path}: {exc}") from exc
    ver = data.get("project", {}).get("version")
    if isinstance(ver, str) and ver.strip():
        return ver.strip()
    raise ReleaseBundleError(f"Could not read [project].version from {pyproject_path}")


def _parse_server_api_version(constants_path: Path) -> int:
    text = constants_path.read_text(encoding="utf-8")
    m = re.search(r"^SERVER_API_VERSION\s*=\s*(\d+)\s*$", text, re.MULTILINE)
    if not m:
        raise ReleaseBundleError(f"Could not read SERVER_API_VERSION from {constants_path}")
    return int(m.group(1))


def verify_version_parity(repo_root: Path, *, expect_tag: str | None = None) -> tuple[str, str]:
    """Verify plugin.json, .claude-plugin/plugin.json, pyproject.toml, and __init__.py share one version."""
    plugin_json = json.loads((repo_root / "plugin.json").read_text(encoding="utf-8"))
    plugin_ver = str(plugin_json.get("version") or "").strip()
    if not SEMVER_RE.match(plugin_ver) or plugin_ver.startswith("v"):
        raise ReleaseBundleError(f"plugin.json version must be MAJOR.MINOR.PATCH, got {plugin_ver!r}")

    claude_json = json.loads((repo_root / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8"))
    claude_ver = str(claude_json.get("version") or "").strip()
    pyproject_ver = _parse_pyproject_version(repo_root / "server" / "pyproject.toml")

    init_text = (repo_root / "server" / "src" / "financial_planner" / "__init__.py").read_text(encoding="utf-8")
    init_match = re.search(r'^__version__\s*=\s*"([^"]+)"', init_text, re.MULTILINE)
    init_ver = init_match.group(1).strip() if init_match else ""

    mismatches = [
        f"{label}={val!r}"
        for label, val in (
            (".claude-plugin/plugin.json", claude_ver),
            ("server/pyproject.toml", pyproject_ver),
            ("server/src/financial_planner/__init__.py", init_ver),
        )
        if val != plugin_ver
    ]
    if mismatches:
        raise ReleaseBundleError(
            f"Version mismatch across manifests (plugin.json={plugin_ver!r}): {', '.join(mismatches)}"
        )

    tag = f"v{plugin_ver}"
    if expect_tag:
        clean_tag = expect_tag.strip()
        if clean_tag.startswith("refs/tags/"):
            clean_tag = clean_tag[len("refs/tags/") :]
        if clean_tag != tag:
            raise ReleaseBundleError(
                f"Expected release tag '{clean_tag}' does not match manifest version '{plugin_ver}' (expected '{tag}')."
            )
    return plugin_ver, tag


def verify_dashboard_html(html_path: Path) -> tuple[int, str, list[str]]:
    """Validate built dashboard.html exists, obeys CSP, and stays within Antigravity's size cap."""
    if not html_path.is_file() or html_path.is_symlink():
        raise ReleaseBundleError(
            f"Built UI bundle not found at '{html_path}'. Run `cd ui && npm ci && npm run build` first."
        )
    raw = html_path.read_bytes()
    size = len(raw)
    _verify_dashboard_html_bytes(
        raw,
        label=f"Built UI bundle '{html_path}'",
        max_bytes=UI_BUNDLE_HARD_LIMIT_BYTES,
        error_cls=ReleaseBundleError,
    )
    warnings: list[str] = []
    if size >= UI_BUNDLE_SOFT_LIMIT_BYTES:
        warnings.append(
            f"UI bundle is {size / (1024 * 1024):.2f} MiB (above 2 MiB target, below 10 MiB hard limit)."
        )
    return size, sha256_bytes(raw), warnings


def _detect_git_commit(repo_root: Path) -> str:
    git_bin = shutil.which("git")
    if not git_bin or not (repo_root / ".git").exists():
        return "unknown"
    try:
        res = subprocess.run(  # noqa: S603
            [git_bin, "-C", str(repo_root), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
            timeout=5,
        )
    except OSError:
        return "unknown"
    if res.returncode == 0 and res.stdout.strip():
        return res.stdout.strip()
    return "unknown"


def _assert_no_symlink_in_rel_path(repo_root: Path, rel: str) -> Path:
    """Resolve `repo_root / rel`, rejecting any symlink along intermediate parent segments or the leaf."""
    resolved_root = repo_root.resolve()
    cur = resolved_root
    for part in Path(rel).parts:
        cur = cur / part
        if cur.is_symlink():
            raise ReleaseBundleError(f"Refusing to package symlink path: {rel}")
    resolved = cur.resolve()
    try:
        resolved.relative_to(resolved_root)
    except ValueError as exc:
        raise ReleaseBundleError(f"Path escapes repository root: {rel}") from exc
    return resolved


def _collect_release_files(repo_root: Path) -> list[tuple[str, Path]]:
    """Collect and validate strictly allowlisted release files as sorted (arcname, path) pairs."""
    resolved_root = repo_root.resolve()
    collected: dict[str, Path] = {}

    for rel in (*INCLUDED_ROOT_FILES, *INCLUDED_STATIC_FILES):
        src = _assert_no_symlink_in_rel_path(resolved_root, rel)
        if not src.is_file():
            raise ReleaseBundleError(f"Required release file missing: {rel}")
        collected[rel] = src

    for tree_rel in INCLUDED_TREES:
        tree_root = _assert_no_symlink_in_rel_path(resolved_root, tree_rel)
        if not tree_root.is_dir():
            raise ReleaseBundleError(f"Required release directory missing or symlinked: {tree_rel}")
        for item in sorted(tree_root.rglob("*")):
            if item.is_symlink():
                raise ReleaseBundleError(f"Refusing to package symlink inside release tree: {item}")
            rel_parts = item.relative_to(resolved_root).parts
            if any(part in EXCLUDED_DIR_NAMES for part in rel_parts):
                continue
            if not item.is_file():
                continue
            if item.name in FORBIDDEN_FILENAMES or item.name.startswith(".env."):
                raise ReleaseBundleError(f"Forbidden private/local file found in release tree: {item}")
            if item.suffix.lower() not in ALLOWED_TREE_EXTENSIONS:
                raise ReleaseBundleError(
                    f"Unexpected file extension '{item.suffix}' found in release tree: {item.relative_to(resolved_root).as_posix()}"
                )
            resolved_item = item.resolve()
            try:
                resolved_item.relative_to(resolved_root)
            except ValueError as exc:
                raise ReleaseBundleError(f"Release file escapes repository root: {item}") from exc
            arcname = item.relative_to(resolved_root).as_posix()
            collected[arcname] = item

    for tree_rel, allowed_exts in INCLUDED_OPTIONAL_ASSET_TREES:
        tree_root = _assert_no_symlink_in_rel_path(resolved_root, tree_rel)
        if not tree_root.exists():
            continue
        if not tree_root.is_dir():
            raise ReleaseBundleError(f"Expected asset directory at '{tree_rel}', found non-directory.")
        for item in sorted(tree_root.rglob("*")):
            if item.is_symlink():
                raise ReleaseBundleError(f"Refusing to package symlink inside release asset tree: {item}")
            rel_parts = item.relative_to(resolved_root).parts
            if any(part in EXCLUDED_DIR_NAMES for part in rel_parts):
                continue
            if not item.is_file():
                continue
            if item.name in FORBIDDEN_FILENAMES or item.name.startswith(".env."):
                raise ReleaseBundleError(f"Forbidden private/local file found in release asset tree: {item}")
            if item.suffix.lower() not in allowed_exts:
                raise ReleaseBundleError(
                    f"Unexpected file extension '{item.suffix}' found in release asset tree: "
                    f"{item.relative_to(resolved_root).as_posix()}"
                )
            resolved_item = item.resolve()
            try:
                resolved_item.relative_to(resolved_root)
            except ValueError as exc:
                raise ReleaseBundleError(f"Release asset escapes repository root: {item}") from exc
            if item.suffix.lower() == ".png":
                with item.open("rb") as fh:
                    header = fh.read(len(PNG_SIGNATURE))
                if header != PNG_SIGNATURE:
                    raise ReleaseBundleError(
                        f"Asset '{item.relative_to(resolved_root).as_posix()}' does not have a valid PNG signature."
                    )
            arcname = item.relative_to(resolved_root).as_posix()
            collected[arcname] = item

    # Ensure every local `./assets/...` or `assets/...` path referenced in README.md is packaged in the release zip.
    readme_text = (resolved_root / "README.md").read_text(encoding="utf-8")
    referenced_assets = sorted(
        {m.group(2) or m.group(3) for m in README_LOCAL_ASSET_RE.finditer(readme_text) if (m.group(2) or m.group(3))}
    )
    missing_assets = [rel for rel in referenced_assets if rel not in collected]
    if missing_assets:
        raise ReleaseBundleError(
            f"README.md references local asset(s) missing from release bundle: {', '.join(missing_assets)}"
        )

    # Enforce installer/updater zip safety caps upfront so `--verify-only` catches budget regressions before publish.
    # Reserve 2 slots for generated `RELEASE_METADATA.json` (both archives) and `manifest.json` (`.mcpb`).
    if len(collected) + 2 > MAX_ZIP_FILES:
        raise ReleaseBundleError(
            f"Release bundle has {len(collected) + 2} files, exceeding installer limit ({MAX_ZIP_FILES})."
        )
    seen_ci: set[str] = {"release_metadata.json", "manifest.json"}
    total_bytes = 0
    for arcname, src in sorted(collected.items()):
        _safe_zip_member_path(arcname, error_cls=ReleaseBundleError)
        ci_key = arcname.casefold()
        if ci_key in seen_ci:
            raise ReleaseBundleError(f"Case-colliding release bundle path is forbidden: {arcname!r}")
        seen_ci.add(ci_key)
        fsize = src.stat().st_size
        if fsize > MAX_ZIP_SINGLE_FILE_BYTES:
            raise ReleaseBundleError(
                f"Release file '{arcname}' ({fsize} bytes) exceeds installer single-file cap ({MAX_ZIP_SINGLE_FILE_BYTES})."
            )
        total_bytes += fsize
    if total_bytes > MAX_ZIP_TOTAL_BYTES - 65536:
        raise ReleaseBundleError(
            f"Release bundle uncompressed size ({total_bytes} bytes) exceeds installer safety cap ({MAX_ZIP_TOTAL_BYTES})."
        )

    # Ensure every SKILL.md stays under Antigravity's 24 KB body limit.
    for arcname, src in collected.items():
        if arcname.startswith("skills/") and arcname.endswith("/SKILL.md"):
            size = src.stat().st_size
            if size >= 24_000:
                raise ReleaseBundleError(
                    f"Skill '{arcname}' is {size} bytes, exceeding Antigravity's 24,000-byte loader cap."
                )

    # Zero-leak scan on every packaged text file (skip compiled dashboard.html, verified by CSP check, and validated PNGs).
    ui_rel_posix = UI_BUNDLE_REL.as_posix()
    for arcname, src in collected.items():
        if arcname == ui_rel_posix or src.suffix.lower() == ".png":
            continue
        content = src.read_text(encoding="utf-8", errors="ignore")
        for label, pattern in ZERO_LEAK_PATTERNS:
            if pattern.search(content):
                raise ReleaseBundleError(f"Zero-leak check failed for '{arcname}': matched {label}")

    if ui_rel_posix not in collected:
        raise ReleaseBundleError(f"Built UI bundle '{ui_rel_posix}' was not collected.")

    return sorted(collected.items(), key=lambda pair: pair[0])


# Not `UV_PROJECT` (uv rejects empty; overridden via `--project`), nor `UV_NO_SYNC` / `UV_NO_PROJECT` /
# `UV_LOCKED` / `UV_ACTIVE` (uv rejects empty boolish vars; explicitly set to `"0"` below).
DESKTOP_BLANKED_ENV = (
    "UV_PROJECT_ENVIRONMENT",
    "VIRTUAL_ENV",
    "PYTHONPATH",
    "PYTHONHOME",
    "PLUGIN_ROOT",
    "PLUGIN_DATA",
)


def _desktop_manifest_bytes(repo_root: Path) -> bytes:
    """Generate the Claude Desktop extension manifest (MCPB 0.4) from `plugin.json`.

    The server keeps its virtualenv inside the extension folder, so it never shares one with an
    Antigravity or Claude Code install of a different version.
    """
    plugin = json.loads((repo_root / "plugin.json").read_text(encoding="utf-8"))
    manifest: dict[str, Any] = {
        "manifest_version": "0.4",
        "name": plugin["name"],
        "display_name": plugin.get("displayName") or plugin["name"],
        "version": plugin["version"],
        "description": plugin.get("description") or plugin["name"],
        "author": plugin.get("author") or {"name": plugin["name"]},
        "license": "Apache-2.0",
        "server": {
            "type": "uv",
            "entry_point": "server/src/financial_planner/main.py",
            "mcp_config": {
                "command": "uv",
                "args": [
                    "--directory",
                    "${__dirname}/server",
                    "--project",
                    "${__dirname}/server",
                    "run",
                    "--frozen",
                    "--no-config",
                    "financial-planner-mcp",
                    "--host-mode",
                    "claude-desktop",
                ],
                "env": {
                    "PYTHONUTF8": "1",
                    "PYTHONDONTWRITEBYTECODE": "1",
                    "UV_COMPILE_BYTECODE": "1",
                    "UV_NO_PROGRESS": "1",
                    "UV_NO_SYNC": "0",
                    "UV_NO_PROJECT": "0",
                    "UV_LOCKED": "0",
                    "UV_ACTIVE": "0",
                    # Never inherit another project's environment or host paths (`launch_mcp.py` strips these too).
                    **dict.fromkeys(DESKTOP_BLANKED_ENV, ""),
                    # Blank or unexpanded values fall back to the default folder (see `_data_dir.py`).
                    "FINANCIAL_PLANNER_DATA_DIR": "${user_config.data_dir}",
                },
            },
        },
        "user_config": {
            "data_dir": {
                "type": "directory",
                "title": "Private data folder",
                "description": (
                    "Optional. Choose an existing Financial Planner data folder to share its ledger, "
                    "or leave empty to use the default."
                ),
                "required": False,
            }
        },
        "compatibility": {
            "platforms": ["darwin", "win32", "linux"],
            "runtimes": {"python": ">=3.12"},
        },
    }
    if isinstance(plugin.get("repository"), dict):
        manifest["repository"] = plugin["repository"]
    return (json.dumps(manifest, indent=2, ensure_ascii=False) + "\n").encode("utf-8")


def _write_deterministic_zip(
    dest: Path, entries: list[tuple[str, Path]], generated: dict[str, bytes]
) -> None:
    """Atomically write `entries` plus `generated` files with fixed timestamps and modes."""

    def add(zf: zipfile.ZipFile, arcname: str, data: bytes) -> None:
        info = zipfile.ZipInfo(filename=arcname, date_time=FIXED_ZIP_TIMESTAMP)
        info.compress_type = zipfile.ZIP_DEFLATED
        # Preserve executable bit for scripts/hooks on POSIX while keeping regular files 0644.
        mode = 0o755 if arcname.startswith("hooks/") and arcname.endswith(".py") else 0o644
        info.external_attr = (0o100000 | mode) << 16
        zf.writestr(info, data)

    tmp = dest.with_name(f".{dest.name}.tmp")
    try:
        with zipfile.ZipFile(tmp, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
            for arcname, src_path in entries:
                add(zf, arcname, src_path.read_bytes())
            for arcname, data in generated.items():
                add(zf, arcname, data)
        size = tmp.stat().st_size
        if size > MAX_DOWNLOAD_BYTES:
            raise ReleaseBundleError(
                f"Release archive '{dest.name}' size ({size} bytes) exceeds installer download cap ({MAX_DOWNLOAD_BYTES})."
            )
        tmp.replace(dest)
    finally:
        tmp.unlink(missing_ok=True)


def build_release_bundle(
    repo_root: Path,
    *,
    output_dir: Path,
    expect_tag: str | None = None,
    commit_sha: str | None = None,
    built_at: str | None = None,
    verify_only: bool = False,
) -> ReleaseBuildResult:
    """Validate repo state and build deterministic Antigravity release artifacts."""
    root = repo_root.resolve()
    version, tag = verify_version_parity(root, expect_tag=expect_tag)
    _, dashboard_sha, warnings = verify_dashboard_html(root / UI_BUNDLE_REL)
    for warn in warnings:
        print(f"[WARN] {warn}")

    server_api_version = _parse_server_api_version(
        root / "server" / "src" / "financial_planner" / "constants.py"
    )
    entries = _collect_release_files(root)
    entry_names = {arcname for arcname, _ in entries}
    desktop_manifest_bytes = _desktop_manifest_bytes(root)
    desktop_manifest = json.loads(desktop_manifest_bytes.decode("utf-8"))
    entry_point = desktop_manifest.get("server", {}).get("entry_point")
    if not isinstance(entry_point, str) or entry_point not in entry_names:
        raise ReleaseBundleError(
            f"Generated .mcpb manifest entry_point '{entry_point}' is not present in release files."
        )
    managed_files = sorted([arcname for arcname, _ in entries] + ["RELEASE_METADATA.json"])

    resolved_sha = (commit_sha or _detect_git_commit(root)).strip()
    resolved_built_at = (
        built_at.strip()
        if built_at
        else datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    )
    metadata: dict[str, Any] = {
        "schema_version": 1,
        "plugin_name": "financial-planner",
        "install_source": "release_archive",
        "version": version,
        "tag": tag,
        "commit_sha": resolved_sha,
        "built_at": resolved_built_at,
        "server_api_version": server_api_version,
        "dashboard_html_sha256": dashboard_sha,
        "managed_files": managed_files,
    }
    metadata_bytes = (json.dumps(metadata, indent=2) + "\n").encode("utf-8")

    out_dir = output_dir.resolve()
    zip_name = f"financial-planner-{tag}-plugin.zip"
    mcpb_name = f"financial-planner-{tag}.mcpb"
    dashboard_name = f"dashboard-{tag}.html"
    zip_path = out_dir / zip_name
    mcpb_path = out_dir / mcpb_name
    dashboard_path = out_dir / dashboard_name
    checksums_path = out_dir / "SHA256SUMS.txt"

    if verify_only:
        return ReleaseBuildResult(
            version=version,
            tag=tag,
            zip_path=zip_path,
            mcpb_path=mcpb_path,
            dashboard_path=dashboard_path,
            checksums_path=checksums_path,
            zip_sha256="",
            dashboard_sha256=dashboard_sha,
            file_count=len(managed_files),
            metadata=metadata,
        )

    out_dir.mkdir(parents=True, exist_ok=True)

    # Copy standalone dashboard HTML
    shutil.copyfile(root / UI_BUNDLE_REL, dashboard_path)

    generated = {"RELEASE_METADATA.json": metadata_bytes}
    _write_deterministic_zip(zip_path, entries, generated)
    _write_deterministic_zip(mcpb_path, entries, {**generated, "manifest.json": desktop_manifest_bytes})

    zip_sha = sha256_file(zip_path)
    checksum_lines = [
        f"{zip_sha}  {zip_name}\n",
        f"{sha256_file(mcpb_path)}  {mcpb_name}\n",
        f"{dashboard_sha}  {dashboard_name}\n",
    ]
    installer_src = root / "scripts" / "install_plugin.py"
    if installer_src.is_file() and not installer_src.is_symlink():
        installer_dst = out_dir / "install_plugin.py"
        shutil.copyfile(installer_src, installer_dst)
        installer_sha = sha256_file(installer_dst)
        checksum_lines.append(f"{installer_sha}  install_plugin.py\n")
    checksums_path.write_text("".join(checksum_lines), encoding="utf-8", newline="\n")

    return ReleaseBuildResult(
        version=version,
        tag=tag,
        zip_path=zip_path,
        mcpb_path=mcpb_path,
        dashboard_path=dashboard_path,
        checksums_path=checksums_path,
        zip_sha256=zip_sha,
        dashboard_sha256=dashboard_sha,
        file_count=len(managed_files),
        metadata=metadata,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Package a self-contained, zero-Node.js Financial Planner Antigravity plugin release."
    )
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=Path(__file__).resolve().parents[1],
        help="Path to the Financial Planner repository root.",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=Path("release-dist"),
        help="Directory where release artifacts will be written (default: release-dist).",
    )
    parser.add_argument(
        "--expect-tag",
        type=str,
        default=None,
        help="Optional git tag (e.g. v0.2.0 or refs/tags/v0.2.0) that must match plugin.json version.",
    )
    parser.add_argument(
        "--commit-sha",
        type=str,
        default=None,
        help="Optional commit SHA override to embed in RELEASE_METADATA.json.",
    )
    parser.add_argument(
        "--verify-only",
        action="store_true",
        help="Validate version parity, CSP bundle, and zero-leak checks without writing artifacts.",
    )
    args = parser.parse_args(argv)

    try:
        res = build_release_bundle(
            args.repo_root,
            output_dir=args.output_dir,
            expect_tag=args.expect_tag,
            commit_sha=args.commit_sha,
            verify_only=args.verify_only,
        )
    except ReleaseBundleError as exc:
        sys.stderr.write(f"[ERROR] {exc}\n")
        return 1

    if args.verify_only:
        print(
            f"[OK] Release bundle verification passed for {res.tag} "
            f"({res.file_count} files, dashboard SHA-256: {res.dashboard_sha256[:12]}...)"
        )
    else:
        print(f"[OK] Built release artifacts for {res.tag} ({res.file_count} files):")
        print(f"  - {res.zip_path} ({res.zip_path.stat().st_size / 1024:.1f} KiB, sha256={res.zip_sha256})")
        print(f"  - {res.mcpb_path} ({res.mcpb_path.stat().st_size / 1024:.1f} KiB)")
        print(f"  - {res.dashboard_path} ({res.dashboard_path.stat().st_size / 1024:.1f} KiB, sha256={res.dashboard_sha256})")
        print(f"  - {res.checksums_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
