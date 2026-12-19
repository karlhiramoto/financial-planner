#!/usr/bin/env python3
# /// script
# requires-python = ">=3.10"
# dependencies = []
# ///
"""Build a self-contained, zero-Node.js Antigravity plugin release bundle.

Produces three verified release artifacts inside `--output-dir` (default: `release-dist/`):
  1. `financial-planner-vX.Y.Z-plugin.zip` — Self-contained Antigravity plugin zip
     including the pre-built single-file MCP App (`server/src/financial_planner/ui_dist/dashboard.html`)
     and `RELEASE_METADATA.json` (with `managed_files` manifest for clean future updates).
  2. `dashboard-vX.Y.Z.html` — Standalone pre-built single-file MCP App HTML bundle.
  3. `SHA256SUMS.txt` — Standard SHA-256 manifest covering both release artifacts.

Uses Python 3.10+ standard library only so it runs anywhere without extra dependencies.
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
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

UI_BUNDLE_REL = Path("server") / "src" / "financial_planner" / "ui_dist" / "dashboard.html"
UI_BUNDLE_SOFT_LIMIT_BYTES = 2 * 1024 * 1024
UI_BUNDLE_HARD_LIMIT_BYTES = 10 * 1024 * 1024
SEMVER_RE = re.compile(r"^v?(\d+\.\d+\.\d+)$")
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
    "server/pyproject.toml",
    "server/uv.lock",
)

INCLUDED_TREES: tuple[str, ...] = (
    "skills",
    "server/src/financial_planner",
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

ZERO_LEAK_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("Private key block", re.compile(r"-----BEGIN (?:RSA |EC |DSA |OPENSSH |ENCRYPTED )?PRIVATE KEY-----")),
    ("SimpleFIN live credential URL", re.compile(r"https://[^/\s:]+:[^/\s@]+@bridge\.simplefin\.org")),
    ("OAuth/API bearer token", re.compile(r"\b(?:ya29\.[A-Za-z0-9_-]{20,}|ghp_[A-Za-z0-9]{20,}|AIza[A-Za-z0-9_-]{30,})\b")),
    ("JWT token", re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b")),
    ("Cloud/LLM API key", re.compile(r"\b(?:AKIA[0-9A-Z]{16}|sk-(?:ant-|proj-)?[A-Za-z0-9_-]{20,})\b")),
    ("Plaid live production access token", re.compile(r"\baccess-production-[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b")),
    ("Personal Gmail address", re.compile(r"[a-zA-Z0-9._%+-]+@gmail\.com")),
    ("Live Google Sheet URL with real ID", re.compile(r"docs\.google\.com/spreadsheets/d/[A-Za-z0-9_-]{25,}")),
    ("Live Google Drive folder/file URL with real ID", re.compile(r"drive\.google\.com/(?:drive/folders|file/d)/(?!DEMO_)[A-Za-z0-9_-]{25,}")),
    ("Personal OS user home path", re.compile(r"(?:[A-Za-z]:[/\\]{1,2}Users[/\\]{1,2}|/Users/|/home/)(?!your-user|example|runner|user\b)[a-zA-Z0-9._-]+")),
)


class ReleaseBundleError(RuntimeError):
    """Raised when release packaging or validation fails."""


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


@dataclass(frozen=True)
class ReleaseBuildResult:
    version: str
    tag: str
    zip_path: Path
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
    text = pyproject_path.read_text(encoding="utf-8")
    if sys.version_info >= (3, 11):
        import tomllib

        data = tomllib.loads(text)
        ver = data.get("project", {}).get("version")
        if isinstance(ver, str) and ver.strip():
            return ver.strip()
    in_project = False
    for raw_line in text.splitlines():
        line = raw_line.split("#", 1)[0].strip()
        if line.startswith("[") and line.endswith("]"):
            in_project = line == "[project]"
            continue
        if in_project:
            m = re.match(r'^version\s*=\s*"([^"]+)"$', line)
            if m:
                return m.group(1).strip()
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
    if size == 0:
        raise ReleaseBundleError(f"Built UI bundle '{html_path}' is empty.")
    if size >= UI_BUNDLE_HARD_LIMIT_BYTES:
        raise ReleaseBundleError(
            f"Built UI bundle '{html_path}' is {size} bytes, exceeding Antigravity's 10 MiB hard limit."
        )
    try:
        text = raw.decode("utf-8", errors="strict")
    except UnicodeDecodeError as exc:
        raise ReleaseBundleError(f"Built UI bundle '{html_path}' is not valid UTF-8.") from exc
    inspector = _CspHtmlInspector()
    inspector.feed(text)
    inspector.close()
    if inspector.violations:
        raise ReleaseBundleError(
            f"Built UI bundle failed CSP single-file check: {', '.join(inspector.violations)}"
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


def _collect_release_files(repo_root: Path) -> list[tuple[str, Path]]:
    """Collect and validate strictly allowlisted release files as sorted (arcname, path) pairs."""
    collected: dict[str, Path] = {}

    for rel in (*INCLUDED_ROOT_FILES, *INCLUDED_STATIC_FILES):
        src = repo_root / rel
        if src.is_symlink():
            raise ReleaseBundleError(f"Refusing to package symlink: {rel}")
        if not src.is_file():
            raise ReleaseBundleError(f"Required release file missing: {rel}")
        collected[rel] = src

    for tree_rel in INCLUDED_TREES:
        tree_root = repo_root / tree_rel
        if tree_root.is_symlink() or not tree_root.is_dir():
            raise ReleaseBundleError(f"Required release directory missing or symlinked: {tree_rel}")
        for item in sorted(tree_root.rglob("*")):
            if item.is_symlink():
                raise ReleaseBundleError(f"Refusing to package symlink inside release tree: {item}")
            rel_parts = item.relative_to(repo_root).parts
            if any(part in EXCLUDED_DIR_NAMES for part in rel_parts):
                continue
            if not item.is_file():
                continue
            if item.name in FORBIDDEN_FILENAMES or item.name.startswith(".env."):
                raise ReleaseBundleError(f"Forbidden private/local file found in release tree: {item}")
            if item.suffix.lower() not in ALLOWED_TREE_EXTENSIONS:
                raise ReleaseBundleError(
                    f"Unexpected file extension '{item.suffix}' found in release tree: {item.relative_to(repo_root).as_posix()}"
                )
            arcname = item.relative_to(repo_root).as_posix()
            collected[arcname] = item

    # Ensure every SKILL.md stays under Antigravity's 24 KB body limit.
    for arcname, src in collected.items():
        if arcname.startswith("skills/") and arcname.endswith("/SKILL.md"):
            size = src.stat().st_size
            if size >= 24_000:
                raise ReleaseBundleError(
                    f"Skill '{arcname}' is {size} bytes, exceeding Antigravity's 24,000-byte loader cap."
                )

    # Zero-leak scan on every packaged file except the compiled dashboard.html (verified by CSP check).
    ui_rel_posix = UI_BUNDLE_REL.as_posix()
    for arcname, src in collected.items():
        if arcname == ui_rel_posix:
            continue
        content = src.read_text(encoding="utf-8", errors="ignore")
        for label, pattern in ZERO_LEAK_PATTERNS:
            if pattern.search(content):
                raise ReleaseBundleError(f"Zero-leak check failed for '{arcname}': matched {label}")

    if ui_rel_posix not in collected:
        raise ReleaseBundleError(f"Built UI bundle '{ui_rel_posix}' was not collected.")

    return sorted(collected.items(), key=lambda pair: pair[0])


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
    managed_files = sorted([arcname for arcname, _ in entries] + ["RELEASE_METADATA.json"])

    resolved_sha = (commit_sha or _detect_git_commit(root)).strip()
    resolved_built_at = (
        built_at.strip()
        if built_at
        else datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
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
    dashboard_name = f"dashboard-{tag}.html"
    zip_path = out_dir / zip_name
    dashboard_path = out_dir / dashboard_name
    checksums_path = out_dir / "SHA256SUMS.txt"

    if verify_only:
        return ReleaseBuildResult(
            version=version,
            tag=tag,
            zip_path=zip_path,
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

    # Write deterministic release zip
    tmp_zip = out_dir / f".{zip_name}.tmp"
    try:
        with zipfile.ZipFile(tmp_zip, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
            for arcname, src_path in entries:
                info = zipfile.ZipInfo(filename=arcname, date_time=FIXED_ZIP_TIMESTAMP)
                info.compress_type = zipfile.ZIP_DEFLATED
                # Preserve executable bit for scripts/hooks on POSIX while keeping regular files 0644.
                mode = 0o755 if arcname.startswith("hooks/") and arcname.endswith(".py") else 0o644
                info.external_attr = (0o100000 | mode) << 16
                zf.writestr(info, src_path.read_bytes())

            meta_info = zipfile.ZipInfo(filename="RELEASE_METADATA.json", date_time=FIXED_ZIP_TIMESTAMP)
            meta_info.compress_type = zipfile.ZIP_DEFLATED
            meta_info.external_attr = (0o100000 | 0o644) << 16
            zf.writestr(meta_info, metadata_bytes)
        tmp_zip.replace(zip_path)
    finally:
        if tmp_zip.exists():
            tmp_zip.unlink()

    zip_sha = sha256_file(zip_path)
    checksum_lines = [
        f"{zip_sha}  {zip_name}\n",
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
        print(f"  - {res.dashboard_path} ({res.dashboard_path.stat().st_size / 1024:.1f} KiB, sha256={res.dashboard_sha256})")
        print(f"  - {res.checksums_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
