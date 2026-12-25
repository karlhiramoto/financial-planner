#!/usr/bin/env python3
"""Collect Playwright UI diff/failure screenshots and render GitHub Markdown reports.

Stdlib-only helper used by `.github/workflows/ci.yml` to:
1. Collect Playwright visual-diff triplets (`*-expected.png`, `*-actual.png`, `*-diff.png`)
   and failure screenshots (`*.png`) from `ui/test-results/` into a flat, URL-safe staging
   directory with a `manifest.json`.
2. Render a GitHub-Flavored Markdown summary (for `$GITHUB_STEP_SUMMARY` and sticky PR
   comments) linking the downloadable Playwright HTML report and embedding inline images
   when raw image URLs are available.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import sys
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote

SCHEMA_VERSION = 1
DEFAULT_MARKER = "<!-- fp-visual-diffs -->"
MAX_IMAGES = 200
MAX_IMAGE_BYTES = 10 * 1024 * 1024  # 10 MiB per PNG safety cap
MAX_INLINE_DIFF_GROUPS = 10
MAX_INLINE_FAILURE_SHOTS = 6
MAX_MARKDOWN_CHARS = 58_000  # Stay safely under GitHub's 65,536-char comment limit

_DIFF_SUFFIX_RE = re.compile(r"^(?P<stem>.+)-(?P<kind>expected|actual|diff)\.png$", re.IGNORECASE)
_UNSAFE_SEGMENT_RE = re.compile(r"[^A-Za-z0-9._-]+")
_ALLOWED_IMAGE_EXT = ".png"


@dataclass(frozen=True)
class DiffGroup:
    label: str
    expected: str | None = None
    actual: str | None = None
    diff: str | None = None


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
    """Clean a test/image label for safe Markdown table & alt-text rendering."""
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


def _is_within(child: Path, parent: Path) -> bool:
    try:
        child.relative_to(parent)
        return True
    except ValueError:
        return False


def collect_screenshots(
    results_dir: Path,
    output_dir: Path,
    *,
    max_images: int = MAX_IMAGES,
    max_image_bytes: int = MAX_IMAGE_BYTES,
) -> VisualDiffManifest:
    """Collect Playwright PNGs from `results_dir` into `output_dir/images/` + `manifest.json`."""
    images_dir = output_dir / "images"
    if output_dir.exists():
        shutil.rmtree(output_dir)
    images_dir.mkdir(parents=True, exist_ok=True)

    diff_buckets: dict[tuple[str, str], dict[str, str]] = {}
    failure_shots: list[FailureScreenshot] = []
    truncated = False
    copied_count = 0

    if results_dir.exists() and results_dir.is_dir():
        root = results_dir.resolve()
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
                candidates.append(resolved)

        for src in candidates:
            if copied_count >= max_images:
                truncated = True
                break
            try:
                size = src.stat().st_size
            except OSError:
                continue
            if size == 0 or size > max_image_bytes:
                continue

            rel = src.relative_to(root)
            dest_name = _sanitize_filename(rel)
            dest = images_dir / dest_name
            shutil.copy2(src, dest)
            copied_count += 1

            match = _DIFF_SUFFIX_RE.match(src.name)
            if match:
                rel_dir = rel.parent.as_posix()
                if rel_dir == ".":
                    rel_dir = ""
                stem = match.group("stem")
                kind = match.group("kind").lower()
                bucket = diff_buckets.setdefault((rel_dir, stem), {})
                bucket[kind] = dest_name
            else:
                label = _sanitize_label(rel.with_suffix("").as_posix())
                failure_shots.append(FailureScreenshot(label=label, path=dest_name))

    diff_groups: list[DiffGroup] = []
    for (rel_dir, stem), files in sorted(diff_buckets.items()):
        label_raw = f"{rel_dir}/{stem}" if rel_dir else stem
        diff_groups.append(
            DiffGroup(
                label=_sanitize_label(label_raw),
                expected=files.get("expected"),
                actual=files.get("actual"),
                diff=files.get("diff"),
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
    data: dict[str, Any] = json.loads(manifest_path.read_text(encoding="utf-8"))
    diff_groups = [
        DiffGroup(
            label=str(item.get("label", "diff")),
            expected=item.get("expected"),
            actual=item.get("actual"),
            diff=item.get("diff"),
        )
        for item in data.get("diff_groups", [])
        if isinstance(item, dict)
    ]
    failure_shots = [
        FailureScreenshot(
            label=str(item.get("label", "failure")),
            path=str(item.get("path", "")),
        )
        for item in data.get("failure_screenshots", [])
        if isinstance(item, dict) and item.get("path")
    ]
    return VisualDiffManifest(
        schema_version=int(data.get("schema_version", SCHEMA_VERSION)),
        total_images=int(data.get("total_images", 0)),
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
        lines.append(f"Detected {', '.join(parts)} ({manifest.total_images} PNG image{'s' if manifest.total_images != 1 else ''}).")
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
    lines.append(f"  - **`{report_artifact_name}`** — Interactive Playwright HTML report (side-by-side / slider / diff views, traces; 7-day retention).")
    if manifest.total_images:
        lines.append(f"  - **`{images_artifact_name}`** — Collected PNG images and `manifest.json` (7-day retention).")
    lines.append("")

    if inline_note:
        lines.append(f"> {inline_note}")
        lines.append("")

    if base_raw_url and (manifest.diff_groups or manifest.failure_screenshots):
        if manifest.diff_groups:
            lines.append("### Visual Diffs")
            lines.append("")
            for idx, group in enumerate(manifest.diff_groups):
                block = [
                    f"#### `{group.label}`",
                    "",
                    "| Expected | Actual | Diff |",
                    "| :---: | :---: | :---: |",
                    "| "
                    + " | ".join(
                        [
                            _img_cell(base_raw_url, group.expected, f"{group.label} expected"),
                            _img_cell(base_raw_url, group.actual, f"{group.label} actual"),
                            _img_cell(base_raw_url, group.diff, f"{group.label} diff"),
                        ]
                    )
                    + " |",
                    "",
                ]
                if idx == MAX_INLINE_DIFF_GROUPS:
                    lines.append(f"<details><summary>Show remaining {n_diffs - idx} visual diff group(s)</summary>")
                    lines.append("")
                if len("\n".join(lines)) + len("\n".join(block)) > MAX_MARKDOWN_CHARS:
                    lines.append(f"*(Truncated remaining {n_diffs - idx} visual diff group(s) to stay within GitHub comment limits — see downloadable report.)*")
                    lines.append("")
                    if idx >= MAX_INLINE_DIFF_GROUPS:
                        lines.append("</details>")
                        lines.append("")
                    break
                lines.extend(block)
            else:
                if n_diffs > MAX_INLINE_DIFF_GROUPS:
                    lines.append("</details>")
                    lines.append("")

        if manifest.failure_screenshots:
            lines.append("### Failure Screenshots")
            lines.append("")
            for idx, shot in enumerate(manifest.failure_screenshots):
                url = _join_raw_url(base_raw_url, shot.path)
                block = [
                    f"**`{shot.label}`**",
                    "",
                    f"[![{shot.label}]({url})]({url})",
                    "",
                ]
                if idx == MAX_INLINE_FAILURE_SHOTS:
                    lines.append(f"<details><summary>Show remaining {n_fails - idx} failure screenshot(s)</summary>")
                    lines.append("")
                if len("\n".join(lines)) + len("\n".join(block)) > MAX_MARKDOWN_CHARS:
                    lines.append(f"*(Truncated remaining {n_fails - idx} failure screenshot(s) to stay within GitHub comment limits — see downloadable report.)*")
                    lines.append("")
                    if idx >= MAX_INLINE_FAILURE_SHOTS:
                        lines.append("</details>")
                        lines.append("")
                    break
                lines.extend(block)
            else:
                if n_fails > MAX_INLINE_FAILURE_SHOTS:
                    lines.append("</details>")
                    lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Playwright visual diff collector & Markdown renderer.")
    sub = parser.add_subparsers(dest="command", required=True)

    collect = sub.add_parser("collect", help="Collect PNG screenshots from Playwright test-results/.")
    collect.add_argument("--results-dir", type=Path, required=True, help="Path to ui/test-results/")
    collect.add_argument("--output-dir", type=Path, required=True, help="Staging output directory")

    render = sub.add_parser("render-markdown", help="Render GFM summary / PR comment from manifest.json.")
    render.add_argument("--manifest", type=Path, required=True, help="Path to manifest.json")
    render.add_argument("--run-url", default="", help="GitHub Actions workflow run URL")
    render.add_argument("--base-raw-url", default="", help="Base raw URL where images/ files are published")
    render.add_argument("--report-artifact-name", default="playwright-report")
    render.add_argument("--images-artifact-name", default="playwright-visual-diffs")
    render.add_argument("--marker", default=DEFAULT_MARKER)
    render.add_argument("--inline-note", default="")
    render.add_argument("--out", type=Path, default=None, help="Output Markdown path (defaults to stdout)")

    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    if args.command == "collect":
        manifest = collect_screenshots(args.results_dir, args.output_dir)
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

    return 2


if __name__ == "__main__":
    raise SystemExit(main())
