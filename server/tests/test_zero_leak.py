"""Zero-leak repository scanner ensuring no secrets or personal data enter open-source git."""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]

EXCLUDED_DIRS = {
    ".git",
    ".venv",
    "node_modules",
    "__pycache__",
    ".pytest_cache",
    ".ruff_cache",
    ".mypy_cache",
    ".hypothesis",
    "ui_dist",
    "dist",
    "release-dist",
    "playwright-report",
    "test-results",
}
TEXT_SUFFIXES = {
    ".py",
    ".ts",
    ".tsx",
    ".js",
    ".mjs",
    ".cjs",
    ".json",
    ".md",
    ".sql",
    ".yaml",
    ".yml",
    ".toml",
    ".css",
    ".html",
    ".svg",
    ".csv",
    ".xml",
    ".txt",
    ".sh",
    ".ps1",
}

FORBIDDEN_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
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
]

FORBIDDEN_EXTENSIONS = {".db", ".sqlite", ".sqlite3", ".pem", ".key", ".p12", ".pfx", ".cer", ".der", ".pdf", ".ofx", ".qfx", ".fpbackup", ".enc"}


def _iter_repo_files() -> list[Path]:
    """Enumerate git-tracked files (excluding build/cache dirs), falling back to rglob outside git."""
    if (REPO_ROOT / ".git").exists():
        git_bin = shutil.which("git")
        if git_bin:
            res = subprocess.run(
                [git_bin, "-C", str(REPO_ROOT), "ls-files", "-z"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            if res.returncode == 0:
                tracked: list[Path] = []
                for entry in res.stdout.split("\0"):
                    if not entry:
                        continue
                    rel_parts = Path(entry).parts
                    if any(part in EXCLUDED_DIRS for part in rel_parts):
                        continue
                    full = REPO_ROOT / entry
                    if full.is_file():
                        tracked.append(full)
                return tracked

    files: list[Path] = []
    for path in REPO_ROOT.rglob("*"):
        rel_parts = path.relative_to(REPO_ROOT).parts
        if any(part in EXCLUDED_DIRS for part in rel_parts):
            continue
        if path.is_file():
            files.append(path)
    return files


def test_no_secrets_or_personal_data_in_repo() -> None:
    violations: list[str] = []
    for file_path in _iter_repo_files():
        if file_path.resolve() == Path(__file__).resolve():
            continue
        if file_path.suffix.lower() not in TEXT_SUFFIXES:
            continue
        content = file_path.read_text(encoding="utf-8", errors="ignore")
        for label, pattern in FORBIDDEN_PATTERNS:
            if pattern.search(content):
                violations.append(f"{file_path.relative_to(REPO_ROOT)}: matched {label}")
    assert not violations, "Zero-leak check failed:\n" + "\n".join(violations)


def test_no_private_data_files_or_extensions_in_repo() -> None:
    forbidden_names = {"ledger.db", "demo_ledger.db", "profile.yaml", "credentials.json", "credentials.enc", "token.json", ".env"}
    found: list[str] = []
    for p in _iter_repo_files():
        rel = p.relative_to(REPO_ROOT)
        if p.name in forbidden_names or p.name.startswith(".env."):
            found.append(str(rel))
        elif p.name.startswith(("financial-planner-backup-", "financial-planner-connections-", "pre-import-")) and p.suffix.lower() == ".zip":
            found.append(str(rel))
        elif "backups" in rel.parts and "fixtures" not in rel.parts:
            found.append(str(rel))
        elif p.suffix.lower() in FORBIDDEN_EXTENSIONS and "fixtures" not in rel.parts:
            found.append(str(rel))
    assert not found, f"Private data files must never live in repo: {found}"


def test_no_excluded_cache_or_build_dirs_tracked_in_git() -> None:
    """Ensure force-committed cache/build directories cannot bypass the `EXCLUDED_DIRS` scan."""
    if not (REPO_ROOT / ".git").exists():
        return
    git_bin = shutil.which("git")
    if not git_bin:
        pytest.skip("git executable not available on PATH")
    res = subprocess.run(
        [git_bin, "-C", str(REPO_ROOT), "ls-files", "-z"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert res.returncode == 0, f"git ls-files failed: {res.stderr}"
    tracked_excluded = [
        entry
        for entry in res.stdout.split("\0")
        if entry and any(part in EXCLUDED_DIRS for part in Path(entry).parts)
    ]
    assert not tracked_excluded, f"Excluded cache/build directories must never be tracked in git: {tracked_excluded}"


def test_forbidden_patterns_catch_synthetic_leaks_and_allow_placeholders() -> None:
    """Anti-tautology self-test proving every zero-leak regex detects synthetic leaks without false positives."""
    by_label = dict(FORBIDDEN_PATTERNS)
    synthetic_bad = {
        "Private key block": "-----BEGIN " + "RSA PRIVATE KEY-----\nMIIE...",
        "SimpleFIN live credential URL": "https://user:pass@bridge." + "simplefin.org/simplefin",
        "OAuth/API bearer token": "ghp_" + "A" * 24,
        "JWT token": "eyJhbGciOiJSUzI1NiJ9." + "eyJzdWIiOiIxMjM0NTYifQ." + "SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV",
        "Cloud/LLM API key": "AKIA" + "0123456789ABCDEF",
        "Plaid live production access token": "access-production-" + "11111111-2222-3333-4444-555555555555",
        "Personal Gmail address": "alice.demo" + "@gmail.com",
        "Live Google Sheet URL with real ID": "https://docs.google.com/spreadsheets/d/" + "1AbCdEfGhIjKlMnOpQrStUvWxYz",
        "Live Google Drive folder/file URL with real ID": "https://drive.google.com/drive/folders/" + "1AbCdEfGhIjKlMnOpQrStUvWxYz",
        "Personal OS user home path": "/Users/" + "alice_real/Documents",
    }
    assert set(synthetic_bad.keys()) == set(by_label.keys())
    for label, sample in synthetic_bad.items():
        assert by_label[label].search(sample), f"Pattern '{label}' failed to match synthetic leak sample"

    # Secondary Cloud/LLM API key form (`sk-...`) and double-escaped Windows user path
    assert by_label["Cloud/LLM API key"].search("sk-proj-" + "aB3dE5fG7hI9jK1lM3nO5pQ7")
    assert by_label["Personal OS user home path"].search(r'C:\\Users\\' + r'alice_real\\Documents')

    # Clean placeholders must NOT trigger false positives
    clean_samples = [
        "https://drive.google.com/drive/folders/DEMO_FOLDER_RENTALS",
        "C:/Users/your-user/.gemini/antigravity",
        "/home/user/project",
        "access-sandbox-11111111-2222-3333-4444-555555555555",
    ]
    for clean in clean_samples:
        for label, pat in FORBIDDEN_PATTERNS:
            assert not pat.search(clean), f"Pattern '{label}' false-positived on clean placeholder: {clean}"


def test_iter_repo_files_only_scans_git_tracked_files() -> None:
    """Zero-leak scanner must enumerate `git ls-files` so gitignored local exports never fail developer pytest."""
    if not (REPO_ROOT / ".git").exists():
        return
    git_bin = shutil.which("git")
    if not git_bin:
        pytest.skip("git executable not available on PATH")
    res = subprocess.run(
        [git_bin, "-C", str(REPO_ROOT), "ls-files", "-z"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert res.returncode == 0
    tracked_set = {(REPO_ROOT / entry).resolve() for entry in res.stdout.split("\0") if entry}
    scanned = _iter_repo_files()
    assert scanned, "Expected tracked repository files to be scanned"
    for p in scanned:
        assert p.resolve() in tracked_set, f"Untracked/gitignored path should not be scanned: {p}"
