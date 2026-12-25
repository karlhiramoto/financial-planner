#!/usr/bin/env python3
"""Collect Playwright UI diff/failure screenshots, publish to a git branch, and render GitHub Markdown.

Stdlib-only helper used by `.github/workflows/ci.yml` and `.github/workflows/visual-diffs-cleanup.yml` to:
1. Collect Playwright visual-diff groups (`*-expected.png`, `*-actual.png`, `*-diff.png`, `*-previous.png`)
   and failure screenshots (`*.png`) from `ui/test-results/` into a flat, URL-safe staging directory with
   a `manifest.json`, deduplicating `-retryN` attempts and skipping flaky tests that passed on retry.
2. Render a GitHub-Flavored Markdown summary (for `$GITHUB_STEP_SUMMARY` and sticky PR comments)
   linking downloadable Playwright artifacts and embedding inline images when raw URLs are available.
3. Find an existing `github-actions[bot]` sticky comment from `gh api` JSON without overwriting human comments.
4. Safely publish or prune per-PR prefixes on the orphan `visual-diffs` branch using env-injected git auth
   (never argv), `::add-mask::`, strict `ls-remote` exit-code handling, and rebase/re-clone push retries.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote

SCHEMA_VERSION = 1
DEFAULT_MARKER = "<!-- fp-visual-diffs -->"
DEFAULT_BOT_LOGIN = "github-actions[bot]"
MAX_IMAGES = 200
MAX_IMAGE_BYTES = 10 * 1024 * 1024  # 10 MiB per PNG safety cap
MAX_INLINE_DIFF_GROUPS = 10
MAX_INLINE_FAILURE_SHOTS = 6
MAX_MARKDOWN_CHARS = 58_000  # Stay safely under GitHub's 65,536-char comment limit

_DIFF_SUFFIX_RE = re.compile(
    r"\A(?P<stem>.+)-(?P<kind>expected|actual|diff|previous)\.png\Z",
    re.IGNORECASE,
)
_RETRY_DIR_RE = re.compile(r"\A(?P<base>.+)-retry(?P<attempt>\d+)\Z")
_UNSAFE_SEGMENT_RE = re.compile(r"[^A-Za-z0-9._-]+")
_SAFE_FILENAME_RE = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._-]*\.png\Z")
_SAFE_PREFIX_RE = re.compile(r"\A(pr-[1-9][0-9]*|main)\Z")
_SAFE_BRANCH_RE = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._/-]*\Z")
_SAFE_REPO_RE = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._-]*\Z")
_ALLOWED_IMAGE_EXT = ".png"

_INHERITED_GIT_ENV_EXACT = frozenset(
    {
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_INDEX_FILE",
        "GIT_OBJECT_DIRECTORY",
        "GIT_ALTERNATE_OBJECT_DIRECTORIES",
        "GIT_COMMON_DIR",
        "GIT_CONFIG",
        "GIT_CONFIG_GLOBAL",
        "GIT_CONFIG_SYSTEM",
        "GIT_CONFIG_PARAMETERS",
        "GIT_CONFIG_COUNT",
    }
)


@dataclass(frozen=True)
class DiffGroup:
    label: str
    expected: str | None = None
    actual: str | None = None
    diff: str | None = None
    previous: str | None = None


@dataclass(frozen=True)
class FailureScreenshot:
    label: str
    path: str


@dataclass(frozen=True)
class VisualDiffManifest:
    schema_version: int
    total_images: int
    truncated: bool
    diff_groups: list[DiffGroup]
    failure_screenshots: list[FailureScreenshot]


def _sanitize_label(raw: str) -> str:
    """Clean a test/image label for safe Markdown table, heading & alt-text rendering."""
    cleaned = raw.replace("\r", " ").replace("\n", " ").replace("|", "/").replace("`", "'")
    cleaned = cleaned.replace("[", "(").replace("]", ")").replace("<", "").replace(">", "")
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned or "screenshot"


def _sanitize_filename(rel_path: Path) -> str:
    """Produce a deterministic, flat, URL-safe PNG filename with a short hash suffix."""
    raw = rel_path.as_posix()
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:8]
    stem = _UNSAFE_SEGMENT_RE.sub("-", rel_path.with_suffix("").as_posix()).strip("-._")
    if len(stem) > 80:
        stem = stem[-80:].lstrip("-._")
    stem = stem or "image"
    return f"{stem}-{digest}.png"


def _validate_manifest_filename(value: Any) -> str | None:
    """Return a validated flat PNG filename from manifest data, or None if invalid."""
    if not isinstance(value, str):
        return None
    if not _SAFE_FILENAME_RE.match(value):
        return None
    return value


def _is_within(child: Path, parent: Path) -> bool:
    try:
        child.relative_to(parent)
        return True
    except ValueError:
        return False


def _handle_readonly_remove(func: Callable[..., Any], path: str, _exc: BaseException) -> None:
    """Make read-only files (e.g. `.git/objects/pack/*` on Windows) writable before retrying removal."""
    try:
        os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
        func(path)
    except OSError:
        pass


def _remove_path_safely(path: Path) -> None:
    """Remove a file, symlink, or directory cleanly (never raising NotADirectoryError)."""
    if path.is_symlink() or path.is_file():
        path.unlink()
    elif path.is_dir():
        shutil.rmtree(path, onexc=_handle_readonly_remove)


def _validate_output_dir(results_dir: Path, output_dir: Path) -> None:
    """Refuse dangerous `output_dir` paths before any `shutil.rmtree` cleanup."""
    if output_dir.is_symlink():
        raise ValueError(f"Refusing symlink output_dir: {output_dir}")

    output_resolved = output_dir.resolve()
    results_resolved = results_dir.resolve()
    cwd_resolved = Path.cwd().resolve()

    if output_resolved == output_resolved.parent:
        raise ValueError(f"Refusing filesystem root as output_dir: {output_dir}")
    if output_resolved == cwd_resolved or _is_within(cwd_resolved, output_resolved):
        raise ValueError(f"Refusing output_dir that is cwd or an ancestor of cwd: {output_dir}")
    if output_resolved == results_resolved or _is_within(results_resolved, output_resolved):
        raise ValueError(
            f"Refusing output_dir that equals or contains results_dir: {output_dir} vs {results_dir}"
        )

    if output_dir.exists():
        if not output_dir.is_dir():
            raise ValueError(f"Refusing non-directory output_dir: {output_dir}")
        entries = list(output_dir.iterdir())
        if entries:
            by_name = {entry.name: entry for entry in entries}
            allowed_names = {"manifest.json", "images"}
            manifest_entry = by_name.get("manifest.json")
            images_entry = by_name.get("images")
            valid_manifest = (
                manifest_entry is not None
                and not manifest_entry.is_symlink()
                and manifest_entry.is_file()
            )
            valid_images = images_entry is None or (
                not images_entry.is_symlink() and images_entry.is_dir()
            )
            if not set(by_name).issubset(allowed_names) or not valid_manifest or not valid_images:
                raise ValueError(
                    f"Refusing to overwrite non-empty directory that does not look like a "
                    f"prior visual-diffs staging dir: {output_dir}"
                )


def _extract_excluded_attachment_paths(results_json_path: Path, results_root: Path) -> set[Path]:
    """Parse Playwright JSON reporter output and return PNG paths to exclude.

    Excludes:
    - All attachments from tests whose overall status is `expected`, `flaky`, or `skipped`.
    - Attachments from earlier attempts (`results[:-1]`) of multi-attempt `unexpected` tests.
    """
    excluded: set[Path] = set()
    if not results_json_path.is_file():
        return excluded
    try:
        payload = json.loads(results_json_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return excluded
    if not isinstance(payload, dict):
        return excluded

    candidate_bases: list[Path] = [
        Path.cwd().resolve(),
        results_root.parent,
        results_json_path.parent.resolve(),
        results_root,
    ]
    config = payload.get("config")
    if isinstance(config, dict):
        root_dir = config.get("rootDir")
        if isinstance(root_dir, str) and root_dir.strip():
            try:
                candidate_bases.insert(0, Path(root_dir).resolve())
            except OSError:
                pass

    def _record_attachments(result_entry: Any) -> None:
        if not isinstance(result_entry, dict):
            return
        attachments = result_entry.get("attachments")
        if not isinstance(attachments, list):
            return
        for att in attachments:
            if not isinstance(att, dict):
                continue
            raw_path = att.get("path")
            if not isinstance(raw_path, str) or not raw_path:
                continue
            raw_candidate = Path(raw_path)
            if raw_candidate.is_absolute():
                resolved = raw_candidate.resolve()
                if _is_within(resolved, results_root):
                    excluded.add(resolved)
                continue

            matched = False
            for base in candidate_bases:
                resolved = (base / raw_candidate).resolve()
                if _is_within(resolved, results_root) and resolved.is_file():
                    excluded.add(resolved)
                    matched = True
            if not matched:
                fallback = (results_json_path.parent / raw_candidate).resolve()
                if _is_within(fallback, results_root):
                    excluded.add(fallback)

    def _walk_suites(suites: Any) -> None:
        if not isinstance(suites, list):
            return
        for suite in suites:
            if not isinstance(suite, dict):
                continue
            specs = suite.get("specs")
            if isinstance(specs, list):
                for spec in specs:
                    if not isinstance(spec, dict):
                        continue
                    tests = spec.get("tests")
                    if not isinstance(tests, list):
                        continue
                    for test_entry in tests:
                        if not isinstance(test_entry, dict):
                            continue
                        status = str(test_entry.get("status", "")).lower()
                        runs = test_entry.get("results")
                        if not isinstance(runs, list):
                            continue
                        if status in {"expected", "flaky", "skipped"}:
                            for run in runs:
                                _record_attachments(run)
                        elif len(runs) > 1:
                            for run in runs[:-1]:
                                _record_attachments(run)
            _walk_suites(suite.get("suites"))

    _walk_suites(payload.get("suites"))
    return excluded


def _filter_to_latest_retry_dirs(candidates: list[Path], root: Path) -> list[Path]:
    """For `<test-dir>` / `<test-dir>-retryN` directories, keep only the highest attempt."""
    max_attempt_by_base: dict[str, int] = {}
    parsed: list[tuple[Path, str | None, int]] = []

    for path in candidates:
        rel = path.relative_to(root)
        if len(rel.parts) < 2:
            parsed.append((path, None, 0))
            continue
        top_dir = rel.parts[0]
        match = _RETRY_DIR_RE.match(top_dir)
        if match:
            base = match.group("base")
            attempt = int(match.group("attempt"))
        else:
            base = top_dir
            attempt = 0
        prev = max_attempt_by_base.get(base, -1)
        if attempt > prev:
            max_attempt_by_base[base] = attempt
        parsed.append((path, base, attempt))

    return [
        path
        for path, base, attempt in parsed
        if base is None or attempt == max_attempt_by_base[base]
    ]


def collect_screenshots(
    results_dir: Path,
    output_dir: Path,
    *,
    results_json: Path | None = None,
    max_images: int = MAX_IMAGES,
    max_image_bytes: int = MAX_IMAGE_BYTES,
) -> VisualDiffManifest:
    """Collect Playwright PNGs from `results_dir` into `output_dir/images/` + `manifest.json`."""
    _validate_output_dir(results_dir, output_dir)

    images_dir = output_dir / "images"
    if output_dir.exists():
        shutil.rmtree(output_dir, onexc=_handle_readonly_remove)
    images_dir.mkdir(parents=True, exist_ok=True)

    diff_buckets: dict[tuple[str, str], dict[str, str]] = {}
    failure_shots: list[FailureScreenshot] = []
    truncated = False
    copied_count = 0

    if results_dir.exists() and results_dir.is_dir():
        root = results_dir.resolve()
        json_path = results_json if results_json is not None else (root / "results.json")
        excluded_paths = _extract_excluded_attachment_paths(json_path, root)

        candidates: list[Path] = []
        for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
            # Avoid descending into symlinked directories
            dirnames[:] = sorted(d for d in dirnames if not (Path(dirpath) / d).is_symlink())
            for filename in sorted(filenames):
                if not filename.lower().endswith(_ALLOWED_IMAGE_EXT):
                    continue
                path = Path(dirpath) / filename
                if path.is_symlink():
                    continue
                resolved = path.resolve()
                if not _is_within(resolved, root) or not resolved.is_file():
                    continue
                if resolved in excluded_paths:
                    continue
                candidates.append(resolved)

        candidates = _filter_to_latest_retry_dirs(candidates, root)

        for src in candidates:
            try:
                size = src.stat().st_size
            except OSError:
                continue
            if size == 0 or size > max_image_bytes:
                continue

            rel = src.relative_to(root)
            match = _DIFF_SUFFIX_RE.match(src.name)
            if match:
                rel_dir = rel.parent.as_posix()
                if rel_dir == ".":
                    rel_dir = ""
                stem = match.group("stem")
                kind = match.group("kind").lower()
                bucket = diff_buckets.setdefault((rel_dir, stem), {})
                if kind in bucket:
                    # Case-variant collision on case-sensitive FS; keep first deterministically.
                    continue
                if copied_count >= max_images:
                    truncated = True
                    break
                dest_name = _sanitize_filename(rel)
                shutil.copy2(src, images_dir / dest_name)
                copied_count += 1
                bucket[kind] = dest_name
            else:
                if copied_count >= max_images:
                    truncated = True
                    break
                dest_name = _sanitize_filename(rel)
                shutil.copy2(src, images_dir / dest_name)
                copied_count += 1
                label = _sanitize_label(rel.with_suffix("").as_posix())
                failure_shots.append(FailureScreenshot(label=label, path=dest_name))

    diff_groups: list[DiffGroup] = []
    for (rel_dir, stem), files in sorted(diff_buckets.items()):
        if not files:
            continue
        label_raw = f"{rel_dir}/{stem}" if rel_dir else stem
        diff_groups.append(
            DiffGroup(
                label=_sanitize_label(label_raw),
                expected=files.get("expected"),
                actual=files.get("actual"),
                diff=files.get("diff"),
                previous=files.get("previous"),
            )
        )

    manifest = VisualDiffManifest(
        schema_version=SCHEMA_VERSION,
        total_images=copied_count,
        truncated=truncated,
        diff_groups=diff_groups,
        failure_screenshots=failure_shots,
    )
    (output_dir / "manifest.json").write_text(
        json.dumps(asdict(manifest), indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    return manifest


def load_manifest(manifest_path: Path) -> VisualDiffManifest:
    """Load and validate a `manifest.json` written by `collect_screenshots`."""
    try:
        raw_text = manifest_path.read_text(encoding="utf-8")
        data: Any = json.loads(raw_text)
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"Malformed manifest JSON at {manifest_path}: {exc}") from exc

    if not isinstance(data, dict):
        raise ValueError(f"Manifest at {manifest_path} must be a JSON object")

    raw_groups = data.get("diff_groups", [])
    if not isinstance(raw_groups, list):
        raw_groups = []
    diff_groups: list[DiffGroup] = []
    for item in raw_groups:
        if not isinstance(item, dict):
            continue
        expected = _validate_manifest_filename(item.get("expected"))
        actual = _validate_manifest_filename(item.get("actual"))
        diff = _validate_manifest_filename(item.get("diff"))
        previous = _validate_manifest_filename(item.get("previous"))
        if not any((expected, actual, diff, previous)):
            continue
        diff_groups.append(
            DiffGroup(
                label=_sanitize_label(str(item.get("label", "diff"))),
                expected=expected,
                actual=actual,
                diff=diff,
                previous=previous,
            )
        )

    raw_shots = data.get("failure_screenshots", [])
    if not isinstance(raw_shots, list):
        raw_shots = []
    failure_shots: list[FailureScreenshot] = []
    for item in raw_shots:
        if not isinstance(item, dict):
            continue
        path = _validate_manifest_filename(item.get("path"))
        if not path:
            continue
        failure_shots.append(
            FailureScreenshot(
                label=_sanitize_label(str(item.get("label", "failure"))),
                path=path,
            )
        )

    raw_schema = data.get("schema_version", SCHEMA_VERSION)
    schema_version = (
        raw_schema if isinstance(raw_schema, int) and not isinstance(raw_schema, bool) else SCHEMA_VERSION
    )
    total_images = (
        sum(
            sum(1 for fname in (g.expected, g.actual, g.diff, g.previous) if fname)
            for g in diff_groups
        )
        + len(failure_shots)
    )

    return VisualDiffManifest(
        schema_version=schema_version,
        total_images=total_images,
        truncated=bool(data.get("truncated", False)),
        diff_groups=diff_groups,
        failure_screenshots=failure_shots,
    )


def _join_raw_url(base_raw_url: str, filename: str) -> str:
    return f"{base_raw_url.rstrip('/')}/{quote(filename, safe='')}"


def _img_cell(base_raw_url: str, filename: str | None, alt: str) -> str:
    if not filename:
        return "*(missing)*"
    url = _join_raw_url(base_raw_url, filename)
    safe_alt = _sanitize_label(alt)
    return f"[![{safe_alt}]({url})]({url})"


def render_markdown(
    manifest: VisualDiffManifest,
    *,
    run_url: str = "",
    base_raw_url: str = "",
    report_artifact_name: str = "playwright-report",
    images_artifact_name: str = "playwright-visual-diffs",
    marker: str = DEFAULT_MARKER,
    inline_note: str = "",
) -> str:
    """Render a GFM report suitable for `$GITHUB_STEP_SUMMARY` and sticky PR comments."""
    lines: list[str] = []
    if marker:
        lines.append(marker)
    lines.append("## Playwright E2E UI Failure & Visual Diff Report")
    lines.append("")

    n_diffs = len(manifest.diff_groups)
    n_fails = len(manifest.failure_screenshots)
    if n_diffs or n_fails:
        parts: list[str] = []
        if n_diffs:
            parts.append(f"**{n_diffs}** visual diff group{'s' if n_diffs != 1 else ''}")
        if n_fails:
            parts.append(f"**{n_fails}** failure screenshot{'s' if n_fails != 1 else ''}")
        lines.append(
            f"Detected {', '.join(parts)} "
            f"({manifest.total_images} PNG image{'s' if manifest.total_images != 1 else ''})."
        )
    else:
        lines.append("Playwright E2E failed, but no visual diff or failure screenshot PNGs were captured.")

    if manifest.truncated:
        lines.append(f"> Note: Image collection was capped at {MAX_IMAGES} PNG files.")
    lines.append("")

    lines.append("### Downloadable Artifacts")
    if run_url:
        lines.append(f"- Open the [workflow run summary & artifacts]({run_url}) to download:")
    else:
        lines.append("- Download from this workflow run's **Artifacts** section:")
    lines.append(
        f"  - **`{report_artifact_name}`** — Interactive Playwright HTML report "
        f"(side-by-side / slider / diff views, traces; 7-day retention)."
    )
    if manifest.total_images:
        lines.append(
            f"  - **`{images_artifact_name}`** — Collected PNG images and `manifest.json` (7-day retention)."
        )
    lines.append("")

    if inline_note:
        clean_note = inline_note.replace("\r", " ").replace("\n", " ").strip()
        if clean_note:
            lines.append(f"> {clean_note}")
            lines.append("")

    if base_raw_url and (manifest.diff_groups or manifest.failure_screenshots):
        if manifest.diff_groups:
            lines.append("### Visual Diffs")
            lines.append("")
            details_open = False
            for idx, group in enumerate(manifest.diff_groups):
                safe_label = _sanitize_label(group.label)
                if group.previous:
                    header = "| Expected | Actual | Diff | Previous |"
                    divider = "| :---: | :---: | :---: | :---: |"
                    cells = [
                        _img_cell(base_raw_url, group.expected, f"{safe_label} expected"),
                        _img_cell(base_raw_url, group.actual, f"{safe_label} actual"),
                        _img_cell(base_raw_url, group.diff, f"{safe_label} diff"),
                        _img_cell(base_raw_url, group.previous, f"{safe_label} previous"),
                    ]
                else:
                    header = "| Expected | Actual | Diff |"
                    divider = "| :---: | :---: | :---: |"
                    cells = [
                        _img_cell(base_raw_url, group.expected, f"{safe_label} expected"),
                        _img_cell(base_raw_url, group.actual, f"{safe_label} actual"),
                        _img_cell(base_raw_url, group.diff, f"{safe_label} diff"),
                    ]
                block = [
                    f"#### `{safe_label}`",
                    "",
                    header,
                    divider,
                    "| " + " | ".join(cells) + " |",
                    "",
                ]
                pending_open: list[str] = []
                if idx == MAX_INLINE_DIFF_GROUPS:
                    pending_open = [
                        f"<details><summary>Show remaining {n_diffs - idx} visual diff group(s)</summary>",
                        "",
                    ]
                trunc_notice = (
                    f"*(Truncated remaining {n_diffs - idx} visual diff group(s) "
                    f"to stay within GitHub comment limits — see downloadable report.)*"
                )
                projected_len = (
                    len("\n".join(lines))
                    + len("\n".join(pending_open))
                    + len("\n".join(block))
                    + len(trunc_notice)
                    + 64
                )
                if projected_len > MAX_MARKDOWN_CHARS:
                    lines.append(trunc_notice)
                    lines.append("")
                    break
                if pending_open:
                    lines.extend(pending_open)
                    details_open = True
                lines.extend(block)
            if details_open:
                lines.append("</details>")
                lines.append("")

        if manifest.failure_screenshots:
            lines.append("### Failure Screenshots")
            lines.append("")
            details_open = False
            for idx, shot in enumerate(manifest.failure_screenshots):
                safe_label = _sanitize_label(shot.label)
                url = _join_raw_url(base_raw_url, shot.path)
                block = [
                    f"**`{safe_label}`**",
                    "",
                    f"[![{safe_label}]({url})]({url})",
                    "",
                ]
                pending_open = []
                if idx == MAX_INLINE_FAILURE_SHOTS:
                    pending_open = [
                        f"<details><summary>Show remaining {n_fails - idx} failure screenshot(s)</summary>",
                        "",
                    ]
                trunc_notice = (
                    f"*(Truncated remaining {n_fails - idx} failure screenshot(s) "
                    f"to stay within GitHub comment limits — see downloadable report.)*"
                )
                projected_len = (
                    len("\n".join(lines))
                    + len("\n".join(pending_open))
                    + len("\n".join(block))
                    + len(trunc_notice)
                    + 64
                )
                if projected_len > MAX_MARKDOWN_CHARS:
                    lines.append(trunc_notice)
                    lines.append("")
                    break
                if pending_open:
                    lines.extend(pending_open)
                    details_open = True
                lines.extend(block)
            if details_open:
                lines.append("</details>")
                lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def find_bot_comment_id(
    comments_payload: Any,
    *,
    marker: str = DEFAULT_MARKER,
    bot_login: str = DEFAULT_BOT_LOGIN,
) -> int | None:
    """Return the first comment ID authored by `bot_login` containing `marker`.

    Accepts either a flat JSON list of comment objects or a `gh api --paginate --slurp`
    list-of-lists.
    """
    if not marker or not marker.strip():
        raise ValueError("marker must be a non-empty string")
    if not isinstance(comments_payload, list):
        raise ValueError("Expected JSON array of issue comments")

    flat: list[Any] = []
    for item in comments_payload:
        if isinstance(item, list):
            flat.extend(item)
        else:
            flat.append(item)

    for comment in flat:
        if not isinstance(comment, dict):
            continue
        user = comment.get("user")
        login = user.get("login") if isinstance(user, dict) else None
        body = comment.get("body")
        cid = comment.get("id")
        if (
            login == bot_login
            and isinstance(body, str)
            and marker in body
            and isinstance(cid, int)
            and not isinstance(cid, bool)
        ):
            return cid
    return None


def _validate_prefix(prefix: str) -> str:
    if not _SAFE_PREFIX_RE.match(prefix):
        raise ValueError(f"Invalid visual-diffs prefix {prefix!r}; expected 'main' or 'pr-<positive-int>'")
    return prefix


def _validate_branch(branch: str) -> str:
    if (
        not _SAFE_BRANCH_RE.match(branch)
        or ".." in branch
        or "//" in branch
        or branch.endswith(("/", ".", ".lock"))
    ):
        raise ValueError(f"Invalid branch name {branch!r}")
    return branch


def _validate_repo(repo: str) -> str:
    if not _SAFE_REPO_RE.match(repo) or ".." in repo:
        raise ValueError(f"Invalid GitHub repository slug {repo!r}; expected 'owner/repo'")
    return repo


def _validate_remote_url(remote_url: str) -> str:
    if (
        not remote_url
        or remote_url.startswith("-")
        or any(ch.isspace() or ord(ch) < 0x20 for ch in remote_url)
    ):
        raise ValueError(f"Invalid git remote URL {remote_url!r}")
    return remote_url


def _write_github_output(output_path: Path, entries: dict[str, str]) -> None:
    """Append single-line `key=value` entries to `$GITHUB_OUTPUT`, rejecting CR/LF injection."""
    lines: list[str] = []
    for key, value in entries.items():
        if "\n" in key or "\r" in key or "=" in key or not key:
            raise ValueError(f"Invalid GITHUB_OUTPUT key: {key!r}")
        if "\n" in value or "\r" in value:
            raise ValueError(f"Refusing multiline value for GITHUB_OUTPUT key {key!r}")
        lines.append(f"{key}={value}\n")
    with output_path.open("a", encoding="utf-8") as fh:
        fh.writelines(lines)


def _git_env_and_mask(token: str | None) -> tuple[dict[str, str], list[str]]:
    """Build sanitized git subprocess env with optional env-injected GitHub HTTP auth (never on argv)."""
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in _INHERITED_GIT_ENV_EXACT
        and not k.startswith(("GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_"))
    }
    env["GIT_TERMINAL_PROMPT"] = "0"
    secrets: list[str] = []
    if token:
        encoded = base64.b64encode(f"x-access-token:{token}".encode("utf-8")).decode("ascii")
        secrets.extend([token, encoded])
        if env.get("GITHUB_ACTIONS", "").lower() == "true":
            print(f"::add-mask::{encoded}", flush=True)
        env["GIT_CONFIG_COUNT"] = "1"
        env["GIT_CONFIG_KEY_0"] = "http.https://github.com/.extraheader"
        env["GIT_CONFIG_VALUE_0"] = f"AUTHORIZATION: basic {encoded}"
    return env, secrets


def _redact(text: str, secrets: list[str]) -> str:
    out = text
    for secret in secrets:
        if secret:
            out = out.replace(secret, "***")
    return out


def _run_git(
    args: list[str],
    *,
    cwd: Path | None,
    env: dict[str, str],
    secrets: list[str],
) -> subprocess.CompletedProcess[str]:
    git_bin = shutil.which("git")
    if not git_bin:
        raise RuntimeError("git executable not found on PATH")
    proc = subprocess.run(  # noqa: S603
        [git_bin, *args],
        cwd=str(cwd) if cwd is not None else None,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )
    return subprocess.CompletedProcess(
        args=proc.args,
        returncode=proc.returncode,
        stdout=_redact(proc.stdout, secrets),
        stderr=_redact(proc.stderr, secrets),
    )


def _run_git_checked(
    args: list[str],
    *,
    cwd: Path | None,
    env: dict[str, str],
    secrets: list[str],
    action: str,
) -> subprocess.CompletedProcess[str]:
    res = _run_git(args, cwd=cwd, env=env, secrets=secrets)
    if res.returncode != 0:
        detail = res.stderr.strip() or res.stdout.strip() or f"exit {res.returncode}"
        raise RuntimeError(f"git {action} failed: {detail}")
    return res


def _configure_bot_identity(repo_dir: Path, *, env: dict[str, str], secrets: list[str]) -> None:
    _run_git_checked(
        ["config", "user.name", "github-actions[bot]"],
        cwd=repo_dir,
        env=env,
        secrets=secrets,
        action="config user.name",
    )
    _run_git_checked(
        ["config", "user.email", "41898282+github-actions[bot]@users.noreply.github.com"],
        cwd=repo_dir,
        env=env,
        secrets=secrets,
        action="config user.email",
    )


def _check_remote_branch(
    remote_url: str,
    branch: str,
    *,
    env: dict[str, str],
    secrets: list[str],
) -> tuple[bool, str | None]:
    """Return `(exists, tip_sha)` via `git ls-remote --exit-code --heads`.

    Raises RuntimeError on network/auth errors (exit codes other than 0 or 2).
    """
    _validate_remote_url(remote_url)
    res = _run_git(
        ["ls-remote", "--exit-code", "--heads", "--", remote_url, f"refs/heads/{branch}"],
        cwd=None,
        env=env,
        secrets=secrets,
    )
    if res.returncode == 0:
        first_line = res.stdout.strip().splitlines()[0] if res.stdout.strip() else ""
        tip_sha = first_line.split()[0] if first_line else None
        return True, tip_sha
    if res.returncode == 2:
        return False, None
    detail = res.stderr.strip() or res.stdout.strip() or f"exit {res.returncode}"
    raise RuntimeError(f"git ls-remote failed with exit {res.returncode} (auth/network error): {detail}")


def _copy_regular_files_no_symlinks(src_dir: Path, dst_dir: Path, *, root_boundary: Path) -> None:
    """Copy regular non-symlink files from `src_dir` to `dst_dir`."""
    for dirpath, dirnames, filenames in os.walk(src_dir, followlinks=False):
        dirnames[:] = sorted(d for d in dirnames if not (Path(dirpath) / d).is_symlink())

        for fname in sorted(filenames):
            fpath = Path(dirpath) / fname
            if fpath.is_symlink():
                continue
            resolved = fpath.resolve()
            if not _is_within(resolved, root_boundary) or not resolved.is_file():
                continue
            rel = fpath.relative_to(src_dir)
            out_path = dst_dir / rel
            out_path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(resolved, out_path)


def _tree_has_symlinks(directory: Path) -> bool:
    for dirpath, dirnames, filenames in os.walk(directory, followlinks=False):
        for name in (*dirnames, *filenames):
            if (Path(dirpath) / name).is_symlink():
                return True
    return False


def publish_to_branch(
    *,
    remote_url: str,
    branch: str,
    prefix: str,
    images_dir: Path,
    commit_message: str,
    token: str | None = None,
    max_retries: int = 4,
) -> str | None:
    """Publish regular non-symlink files from `images_dir` into `<prefix>/` on `branch`.

    Retries on concurrent push races. Returns the pushed commit SHA, or `None` if `images_dir`
    has no eligible regular files.
    """
    _validate_remote_url(remote_url)
    _validate_branch(branch)
    _validate_prefix(prefix)
    if images_dir.is_symlink() or not images_dir.is_dir():
        return None
    eligible_files = [
        item for item in sorted(images_dir.iterdir()) if item.is_file() and not item.is_symlink()
    ]
    if not eligible_files:
        return None

    env, secrets = _git_env_and_mask(token)
    last_err = ""
    attempts = max(1, max_retries)

    for _attempt in range(attempts):
        exists, _tip = _check_remote_branch(remote_url, branch, env=env, secrets=secrets)
        with tempfile.TemporaryDirectory(
            prefix="fp-visual-diffs-", ignore_cleanup_errors=True
        ) as tmp:
            repo_dir = Path(tmp) / "repo"
            if exists:
                _run_git_checked(
                    ["clone", "--depth", "1", "--branch", branch, "--", remote_url, str(repo_dir)],
                    cwd=None,
                    env=env,
                    secrets=secrets,
                    action="clone",
                )
            else:
                repo_dir.mkdir(parents=True, exist_ok=True)
                _run_git_checked(["init", "-b", branch], cwd=repo_dir, env=env, secrets=secrets, action="init")
                _run_git_checked(
                    ["remote", "add", "--", "origin", remote_url],
                    cwd=repo_dir,
                    env=env,
                    secrets=secrets,
                    action="remote add",
                )

            target_dir = repo_dir / prefix
            if target_dir.exists() or target_dir.is_symlink():
                _remove_path_safely(target_dir)
            target_dir.mkdir(parents=True, exist_ok=True)
            for item in eligible_files:
                shutil.copy2(item, target_dir / item.name)

            _configure_bot_identity(repo_dir, env=env, secrets=secrets)
            _run_git_checked(["add", "-A", "--", prefix], cwd=repo_dir, env=env, secrets=secrets, action="add")

            diff_res = _run_git(["diff", "--cached", "--quiet"], cwd=repo_dir, env=env, secrets=secrets)
            if diff_res.returncode == 0 and exists:
                rev = _run_git_checked(["rev-parse", "HEAD"], cwd=repo_dir, env=env, secrets=secrets, action="rev-parse")
                return rev.stdout.strip()

            _run_git_checked(["commit", "-m", commit_message], cwd=repo_dir, env=env, secrets=secrets, action="commit")

            push = _run_git(
                ["push", "origin", f"HEAD:refs/heads/{branch}"],
                cwd=repo_dir,
                env=env,
                secrets=secrets,
            )
            if push.returncode == 0:
                rev = _run_git_checked(["rev-parse", "HEAD"], cwd=repo_dir, env=env, secrets=secrets, action="rev-parse")
                return rev.stdout.strip()

            last_err = push.stderr.strip() or push.stdout.strip() or f"exit {push.returncode}"

    raise RuntimeError(f"git push failed after {attempts} attempt(s): {last_err}")


def prune_branch(
    *,
    remote_url: str,
    branch: str,
    prefix: str | None = None,
    keep_prefixes: set[str] | None = None,
    squash: bool = False,
    commit_message: str = "chore(ci): prune visual-diffs branch",
    token: str | None = None,
    max_retries: int = 4,
) -> bool:
    """Remove stale PR directories from `branch` and optionally squash history to 1 commit.

    Returns True if the remote branch was updated, False if no changes were needed.
    """
    _validate_remote_url(remote_url)
    _validate_branch(branch)
    if prefix is not None and squash:
        raise ValueError("prune_branch `prefix` and `squash=True` are mutually exclusive")
    if prefix is None and not squash:
        raise ValueError("prune_branch requires either `prefix` or `squash=True`")
    if prefix is not None:
        _validate_prefix(prefix)
    if keep_prefixes is not None:
        for kp in keep_prefixes:
            _validate_prefix(kp)

    env, secrets = _git_env_and_mask(token)
    last_err = ""
    attempts = max(1, max_retries)

    for _attempt in range(attempts):
        exists, tip_sha = _check_remote_branch(remote_url, branch, env=env, secrets=secrets)
        if not exists or not tip_sha:
            return False

        with tempfile.TemporaryDirectory(
            prefix="fp-visual-diffs-prune-", ignore_cleanup_errors=True
        ) as tmp:
            repo_dir = Path(tmp) / "repo"
            clone_depth = "2" if squash else "1"
            _run_git_checked(
                ["clone", "--depth", clone_depth, "--branch", branch, "--", remote_url, str(repo_dir)],
                cwd=None,
                env=env,
                secrets=secrets,
                action="clone",
            )

            if squash:
                keep = keep_prefixes if keep_prefixes is not None else set()
                repo_root = repo_dir.resolve()
                top_entries = [p for p in sorted(repo_dir.iterdir()) if p.name != ".git"]
                kept_dirs = [
                    p for p in top_entries if p.name in keep and p.is_dir() and not p.is_symlink()
                ]
                count_res = _run_git_checked(
                    ["rev-list", "--count", "HEAD"],
                    cwd=repo_dir,
                    env=env,
                    secrets=secrets,
                    action="rev-list",
                )
                commit_count = int(count_res.stdout.strip())
                top_names = {p.name for p in top_entries}
                if kept_dirs:
                    clean_tree = top_names == {p.name for p in kept_dirs}
                else:
                    clean_tree = (
                        len(top_entries) == 1
                        and top_entries[0].name == ".gitkeep"
                        and top_entries[0].is_file()
                        and not top_entries[0].is_symlink()
                    )
                has_symlinks = any(p.is_symlink() for p in top_entries) or any(
                    _tree_has_symlinks(d) for d in kept_dirs
                )
                if commit_count == 1 and clean_tree and not has_symlinks:
                    return False

                orphan_dir = Path(tmp) / "orphan"
                orphan_dir.mkdir(parents=True, exist_ok=True)
                _run_git_checked(["init", "-b", branch], cwd=orphan_dir, env=env, secrets=secrets, action="init")
                _run_git_checked(
                    ["remote", "add", "--", "origin", remote_url],
                    cwd=orphan_dir,
                    env=env,
                    secrets=secrets,
                    action="remote add",
                )
                _configure_bot_identity(orphan_dir, env=env, secrets=secrets)

                for kept in kept_dirs:
                    _copy_regular_files_no_symlinks(kept, orphan_dir / kept.name, root_boundary=repo_root)
                if not any(p.name != ".git" for p in orphan_dir.iterdir()):
                    (orphan_dir / ".gitkeep").write_text("", encoding="utf-8")

                _run_git_checked(["add", "-A"], cwd=orphan_dir, env=env, secrets=secrets, action="add")
                _run_git_checked(
                    ["commit", "-m", commit_message],
                    cwd=orphan_dir,
                    env=env,
                    secrets=secrets,
                    action="commit",
                )

                push = _run_git(
                    [
                        "push",
                        f"--force-with-lease=refs/heads/{branch}:{tip_sha}",
                        "origin",
                        f"HEAD:refs/heads/{branch}",
                    ],
                    cwd=orphan_dir,
                    env=env,
                    secrets=secrets,
                )
                if push.returncode == 0:
                    return True
                last_err = push.stderr.strip() or push.stdout.strip() or f"exit {push.returncode}"
                continue

            if prefix is None:
                raise ValueError("prune_branch requires `prefix` when `squash` is False")
            target_dir = repo_dir / prefix
            if not target_dir.exists() and not target_dir.is_symlink():
                return False
            _configure_bot_identity(repo_dir, env=env, secrets=secrets)
            _remove_path_safely(target_dir)
            if not any(p.name != ".git" for p in repo_dir.iterdir()):
                (repo_dir / ".gitkeep").write_text("", encoding="utf-8")
            _run_git_checked(["add", "-A"], cwd=repo_dir, env=env, secrets=secrets, action="add")
            diff_res = _run_git(["diff", "--cached", "--quiet"], cwd=repo_dir, env=env, secrets=secrets)
            if diff_res.returncode == 0:
                return False
            _run_git_checked(
                ["commit", "-m", commit_message],
                cwd=repo_dir,
                env=env,
                secrets=secrets,
                action="commit",
            )
            push = _run_git(
                ["push", "origin", f"HEAD:refs/heads/{branch}"],
                cwd=repo_dir,
                env=env,
                secrets=secrets,
            )
            if push.returncode == 0:
                return True
            last_err = push.stderr.strip() or push.stdout.strip() or f"exit {push.returncode}"

    raise RuntimeError(f"git prune push failed after {attempts} attempt(s): {last_err}")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Playwright visual diff collector, publisher & Markdown renderer.")
    sub = parser.add_subparsers(dest="command", required=True)

    collect = sub.add_parser("collect", help="Collect PNG screenshots from Playwright test-results/.")
    collect.add_argument("--results-dir", type=Path, required=True, help="Path to ui/test-results/")
    collect.add_argument("--output-dir", type=Path, required=True, help="Staging output directory")
    collect.add_argument("--results-json", type=Path, default=None, help="Optional Playwright JSON report path")

    render = sub.add_parser("render-markdown", help="Render GFM summary / PR comment from manifest.json.")
    render.add_argument("--manifest", type=Path, required=True, help="Path to manifest.json")
    render.add_argument("--run-url", default="", help="GitHub Actions workflow run URL")
    render.add_argument("--base-raw-url", default="", help="Base raw URL where images/ files are published")
    render.add_argument("--report-artifact-name", default="playwright-report")
    render.add_argument("--images-artifact-name", default="playwright-visual-diffs")
    render.add_argument("--marker", default=DEFAULT_MARKER)
    render.add_argument("--inline-note", default="")
    render.add_argument("--out", type=Path, default=None, help="Output Markdown path (defaults to stdout)")

    find_comment = sub.add_parser(
        "find-bot-comment",
        help="Read GitHub issue comments JSON from stdin and print the bot sticky comment ID.",
    )
    find_comment.add_argument("--marker", default=DEFAULT_MARKER)
    find_comment.add_argument("--bot-login", default=DEFAULT_BOT_LOGIN)

    publish = sub.add_parser(
        "publish-branch",
        help="Push collected PNGs to an orphan visual-diffs branch with retry on push races.",
    )
    publish.add_argument("--remote-url", required=True)
    publish.add_argument("--branch", default="visual-diffs")
    publish.add_argument("--prefix", required=True, help="Target top-level dir (`main` or `pr-<N>`)")
    publish.add_argument("--images-dir", type=Path, required=True)
    publish.add_argument("--commit-message", required=True)
    publish.add_argument("--repo", default="", help="owner/repo for computing base_raw_url")
    publish.add_argument("--github-output", type=Path, default=None)
    publish.add_argument("--max-retries", type=int, default=4)

    prune = sub.add_parser(
        "prune-branch",
        help="Remove a closed PR directory or squash history on the visual-diffs branch.",
    )
    prune.add_argument("--remote-url", required=True)
    prune.add_argument("--branch", default="visual-diffs")
    prune.add_argument("--prefix", default=None, help="Specific prefix to delete (`pr-<N>`)")
    prune.add_argument("--keep-prefixes", default="", help="Comma-separated prefixes to retain during --squash")
    prune.add_argument("--squash", action="store_true")
    prune.add_argument("--commit-message", default="chore(ci): prune visual-diffs branch")
    prune.add_argument("--max-retries", type=int, default=4)

    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        if args.command == "collect":
            manifest = collect_screenshots(
                args.results_dir,
                args.output_dir,
                results_json=args.results_json,
            )
            print(
                f"Collected {manifest.total_images} PNG(s): "
                f"{len(manifest.diff_groups)} visual diff group(s), "
                f"{len(manifest.failure_screenshots)} failure screenshot(s)."
            )
            return 0

        if args.command == "render-markdown":
            if not args.manifest.is_file():
                manifest = VisualDiffManifest(
                    schema_version=SCHEMA_VERSION,
                    total_images=0,
                    truncated=False,
                    diff_groups=[],
                    failure_screenshots=[],
                )
            else:
                manifest = load_manifest(args.manifest)
            md = render_markdown(
                manifest,
                run_url=args.run_url,
                base_raw_url=args.base_raw_url,
                report_artifact_name=args.report_artifact_name,
                images_artifact_name=args.images_artifact_name,
                marker=args.marker,
                inline_note=args.inline_note,
            )
            if args.out is not None:
                args.out.parent.mkdir(parents=True, exist_ok=True)
                args.out.write_text(md, encoding="utf-8")
            else:
                sys.stdout.write(md)
            return 0

        if args.command == "find-bot-comment":
            raw = sys.stdin.read()
            payload = json.loads(raw) if raw.strip() else []
            cid = find_bot_comment_id(payload, marker=args.marker, bot_login=args.bot_login)
            if cid is not None:
                print(cid)
            return 0

        if args.command == "publish-branch":
            validated_repo = _validate_repo(args.repo) if args.repo else ""
            token = os.environ.get("GH_TOKEN") or None
            sha = publish_to_branch(
                remote_url=args.remote_url,
                branch=args.branch,
                prefix=args.prefix,
                images_dir=args.images_dir,
                commit_message=args.commit_message,
                token=token,
                max_retries=args.max_retries,
            )
            if args.github_output is not None:
                if sha and validated_repo:
                    _write_github_output(
                        args.github_output,
                        {
                            "base_raw_url": f"https://raw.githubusercontent.com/{validated_repo}/{sha}/{args.prefix}",
                            "inline_note": f"Images are pinned to branch `{args.branch}` commit `{sha[:7]}`.",
                        },
                    )
                elif sha:
                    _write_github_output(
                        args.github_output,
                        {
                            "base_raw_url": "",
                            "inline_note": (
                                f"Images published to branch `{args.branch}` commit `{sha[:7]}` "
                                "(pass --repo to compute inline raw URLs)."
                            ),
                        },
                    )
                else:
                    _write_github_output(
                        args.github_output,
                        {
                            "base_raw_url": "",
                            "inline_note": "No PNG screenshots were found in the test results artifact.",
                        },
                    )
            if sha:
                print(sha)
            return 0

        if args.command == "prune-branch":
            token = os.environ.get("GH_TOKEN") or None
            keep: set[str] | None = None
            if args.squash:
                keep = {item.strip() for item in args.keep_prefixes.split(",") if item.strip()}
            updated = prune_branch(
                remote_url=args.remote_url,
                branch=args.branch,
                prefix=args.prefix,
                keep_prefixes=keep,
                squash=args.squash,
                commit_message=args.commit_message,
                token=token,
                max_retries=args.max_retries,
            )
            print("updated" if updated else "no-op")
            return 0
    except (ValueError, RuntimeError, OSError, json.JSONDecodeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    return 2


if __name__ == "__main__":
    raise SystemExit(main())
