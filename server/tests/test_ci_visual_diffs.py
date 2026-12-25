"""Offline unit tests for `scripts/ci_visual_diffs.py`."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from typing import Any

import pytest

_SCRIPT_PATH = Path(__file__).resolve().parents[2] / "scripts" / "ci_visual_diffs.py"


def _load_module() -> Any:
    spec = importlib.util.spec_from_file_location("ci_visual_diffs", _SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    import sys

    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_collect_groups_visual_diffs_and_failure_screenshots(tmp_path: Path) -> None:
    """Visual diff triplets are grouped together; standalone PNGs are failure screenshots."""
    mod = _load_module()
    results = tmp_path / "test-results"
    out = tmp_path / "out"

    diff_dir = results / "all-tabs-overview"
    diff_dir.mkdir(parents=True)
    for name in ("overview-light-expected.png", "overview-light-actual.png", "overview-light-diff.png"):
        (diff_dir / name).write_bytes(b"\x89PNG\r\n\x1a\nfake")

    fail_dir = results / "all-tabs-connections"
    fail_dir.mkdir(parents=True)
    (fail_dir / "test-failed-1.png").write_bytes(b"\x89PNG\r\n\x1a\nfail")

    # Ignored files: empty PNG, non-PNG, and symlink escaping results_dir
    (fail_dir / "empty.png").write_bytes(b"")
    (fail_dir / "trace.zip").write_bytes(b"zip")
    outside = tmp_path / "secret.png"
    outside.write_bytes(b"\x89PNG\r\n\x1a\nsecret")
    try:
        (fail_dir / "escape.png").symlink_to(outside)
    except OSError:
        pass

    manifest = mod.collect_screenshots(results, out)
    assert manifest.total_images == 4
    assert manifest.truncated is False
    assert len(manifest.diff_groups) == 1
    group = manifest.diff_groups[0]
    assert group.expected is not None
    assert group.actual is not None
    assert group.diff is not None
    assert (out / "images" / group.expected).is_file()
    assert (out / "images" / group.actual).is_file()
    assert (out / "images" / group.diff).is_file()

    assert len(manifest.failure_screenshots) == 1
    shot = manifest.failure_screenshots[0]
    assert (out / "images" / shot.path).is_file()

    saved = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
    assert saved["schema_version"] == 1
    assert saved["total_images"] == 4


def test_collect_handles_missing_results_dir_and_cap(tmp_path: Path) -> None:
    """Missing results dir yields empty manifest; max_images cap sets truncated=True."""
    mod = _load_module()
    out_empty = tmp_path / "out-empty"
    empty = mod.collect_screenshots(tmp_path / "does-not-exist", out_empty)
    assert empty.total_images == 0
    assert empty.truncated is False
    assert empty.diff_groups == []
    assert empty.failure_screenshots == []

    results = tmp_path / "many"
    results.mkdir()
    for i in range(4):
        (results / f"shot-{i}.png").write_bytes(b"\x89PNG\r\n\x1a\n" + str(i).encode())

    out_capped = tmp_path / "out-capped"
    capped = mod.collect_screenshots(results, out_capped, max_images=2)
    assert capped.total_images == 2
    assert capped.truncated is True


def test_render_markdown_includes_marker_artifacts_and_inline_images(tmp_path: Path) -> None:
    """Rendered Markdown contains sticky marker, artifact links, and Expected|Actual|Diff inline images."""
    mod = _load_module()
    results = tmp_path / "test-results"
    results.mkdir()
    for suffix in ("expected", "actual", "diff"):
        (results / f"tab-overview-{suffix}.png").write_bytes(b"\x89PNG\r\n\x1a\npng")
    (results / "test-failed-1.png").write_bytes(b"\x89PNG\r\n\x1a\nfail")

    out = tmp_path / "out"
    manifest = mod.collect_screenshots(results, out)
    md = mod.render_markdown(
        manifest,
        run_url="https://github.com/org/repo/actions/runs/123",
        base_raw_url="https://raw.githubusercontent.com/org/repo/abc1234/pr-42",
        inline_note="Pinned to branch `visual-diffs`.",
    )

    assert "<!-- fp-visual-diffs -->" in md
    assert "playwright-report" in md
    assert "playwright-visual-diffs" in md
    assert "| Expected | Actual | Diff |" in md
    assert "https://raw.githubusercontent.com/org/repo/abc1234/pr-42/" in md
    assert "### Visual Diffs" in md
    assert "### Failure Screenshots" in md
    assert "Pinned to branch `visual-diffs`." in md


def test_render_markdown_without_base_url_omits_inline_images(tmp_path: Path) -> None:
    """Without base_raw_url (e.g., fork PR), report still links downloadable artifacts without broken image tags."""
    mod = _load_module()
    results = tmp_path / "test-results"
    results.mkdir()
    (results / "test-failed-1.png").write_bytes(b"\x89PNG\r\n\x1a\nfail")

    out = tmp_path / "out"
    manifest = mod.collect_screenshots(results, out)
    md = mod.render_markdown(
        manifest,
        run_url="https://github.com/org/repo/actions/runs/456",
        base_raw_url="",
    )

    assert "playwright-report" in md
    assert "### Failure Screenshots" not in md
    assert "raw.githubusercontent.com" not in md


def test_render_markdown_collapses_overflow_and_caps_length() -> None:
    """Large failure sets collapse overflow in <details> and stay below GitHub comment limits."""
    mod = _load_module()
    groups = [
        mod.DiffGroup(
            label=f"tab-{i}|[name]",
            expected=f"tab-{i}-exp.png",
            actual=f"tab-{i}-act.png",
            diff=f"tab-{i}-dif.png",
        )
        for i in range(15)
    ]
    manifest = mod.VisualDiffManifest(
        schema_version=1,
        total_images=45,
        truncated=False,
        diff_groups=groups,
        failure_screenshots=[],
    )
    md = mod.render_markdown(
        manifest,
        run_url="https://github.com/org/repo/actions/runs/789",
        base_raw_url="https://raw.githubusercontent.com/org/repo/def5678/pr-99",
    )
    assert "<details><summary>Show remaining 5 visual diff group(s)</summary>" in md
    assert "</details>" in md
    assert len(md) <= 65_536


def test_cli_collect_and_render_roundtrip(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """CLI collect + render-markdown subcommands work end-to-end."""
    mod = _load_module()
    results = tmp_path / "res"
    results.mkdir()
    (results / "modal-expected.png").write_bytes(b"\x89PNG\r\n\x1a\na")
    (results / "modal-actual.png").write_bytes(b"\x89PNG\r\n\x1a\nb")
    out = tmp_path / "staged"
    md_path = tmp_path / "report.md"

    assert mod.main(["collect", "--results-dir", str(results), "--output-dir", str(out)]) == 0
    assert "Collected 2 PNG(s): 1 visual diff group(s), 0 failure screenshot(s)." in capsys.readouterr().out

    assert (
        mod.main(
            [
                "render-markdown",
                "--manifest",
                str(out / "manifest.json"),
                "--run-url",
                "https://example.invalid/run/1",
                "--base-raw-url",
                "https://raw.example.invalid/sha/pr-1",
                "--out",
                str(md_path),
            ]
        )
        == 0
    )
    text = md_path.read_text(encoding="utf-8")
    assert "*(missing)*" in text
    assert "modal" in text
