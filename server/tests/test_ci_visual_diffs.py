"""Offline unit and local-git integration tests for `scripts/ci_visual_diffs.py`."""

from __future__ import annotations

import importlib.util
import io
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

_SCRIPT_PATH = Path(__file__).resolve().parents[2] / "scripts" / "ci_visual_diffs.py"


def _load_module() -> Any:
    spec = importlib.util.spec_from_file_location("ci_visual_diffs", _SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _git(args: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=True,
    )


def test_collect_groups_visual_diffs_including_previous_and_failure_screenshots(tmp_path: Path) -> None:
    """Visual diff triplets + `-previous.png` group together; standalone PNGs are failure screenshots."""
    mod = _load_module()
    results = tmp_path / "test-results"
    out = tmp_path / "out"

    diff_dir = results / "all-tabs-overview"
    diff_dir.mkdir(parents=True)
    for name in (
        "overview-light-expected.png",
        "overview-light-actual.png",
        "overview-light-diff.png",
        "overview-light-previous.png",
    ):
        (diff_dir / name).write_bytes(b"\x89PNG\r\n\x1a\nfake")

    fail_dir = results / "all-tabs-connections"
    fail_dir.mkdir(parents=True)
    (fail_dir / "test-failed-1.png").write_bytes(b"\x89PNG\r\n\x1a\nfail")

    # Ignored files: empty PNG, non-PNG
    (fail_dir / "empty.png").write_bytes(b"")
    (fail_dir / "trace.zip").write_bytes(b"zip")

    manifest = mod.collect_screenshots(results, out)
    assert manifest.total_images == 5
    assert manifest.truncated is False
    assert len(manifest.diff_groups) == 1
    group = manifest.diff_groups[0]
    assert group.expected is not None
    assert group.actual is not None
    assert group.diff is not None
    assert group.previous is not None
    for fname in (group.expected, group.actual, group.diff, group.previous):
        assert (out / "images" / fname).is_file()

    assert len(manifest.failure_screenshots) == 1
    shot = manifest.failure_screenshots[0]
    assert (out / "images" / shot.path).is_file()

    saved = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
    assert saved["schema_version"] == 1
    assert saved["total_images"] == 5

    # Rendering a group with `previous` includes the 4th column.
    md = mod.render_markdown(
        manifest,
        run_url="https://example.invalid/run/1",
        base_raw_url="https://raw.example.invalid/sha/pr-1",
    )
    assert "| Expected | Actual | Diff | Previous |" in md


def test_collect_rejects_in_root_file_symlink_dir_symlink_and_escape_symlink(tmp_path: Path) -> None:
    """Each symlink guard (file symlink inside root, dir symlink, escape symlink) is independently tested."""
    mod = _load_module()
    results = tmp_path / "test-results"
    sub = results / "case-a"
    sub.mkdir(parents=True)
    real_png = sub / "real.png"
    real_png.write_bytes(b"\x89PNG\r\n\x1a\nreal")

    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()
    outside_png = outside_dir / "secret.png"
    outside_png.write_bytes(b"\x89PNG\r\n\x1a\nsecret")

    # 1. File symlink pointing INSIDE results_dir (would pass _is_within if is_symlink() were removed)
    (sub / "in-root-link.png").symlink_to(real_png)
    # 2. File symlink escaping results_dir
    (sub / "escape-link.png").symlink_to(outside_png)
    # 3. Directory symlink pointing outside results_dir
    (results / "linked-dir").symlink_to(outside_dir, target_is_directory=True)

    out = tmp_path / "out"
    manifest = mod.collect_screenshots(results, out)
    assert manifest.total_images == 1
    assert len(manifest.failure_screenshots) == 1
    assert manifest.failure_screenshots[0].label == "case-a/real"
    assert mod._is_within(real_png.resolve(), results.resolve()) is True
    assert mod._is_within(outside_png.resolve(), results.resolve()) is False


def test_collect_enforces_max_image_bytes_and_max_images_without_false_truncation(tmp_path: Path) -> None:
    """Oversized/0-byte trailing PNGs do not trigger false truncation; valid overflow sets truncated=True."""
    mod = _load_module()
    results = tmp_path / "test-results"
    results.mkdir()
    (results / "a-valid.png").write_bytes(b"a" * 32)
    (results / "y-empty.png").write_bytes(b"")
    (results / "z-over-limit.png").write_bytes(b"b" * 33)

    out_size = tmp_path / "out-size"
    m_size = mod.collect_screenshots(results, out_size, max_images=1, max_image_bytes=32)
    assert m_size.total_images == 1
    assert m_size.truncated is False  # trailing 0-byte & >32B files were invalid, not omitted valid images
    assert [s.label for s in m_size.failure_screenshots] == ["a-valid"]

    # Missing dir yields empty manifest
    out_empty = tmp_path / "out-empty"
    empty = mod.collect_screenshots(tmp_path / "does-not-exist", out_empty)
    assert empty.total_images == 0
    assert empty.truncated is False

    # Genuine cap truncation on valid images
    many = tmp_path / "many"
    many.mkdir()
    for i in range(4):
        (many / f"shot-{i}.png").write_bytes(b"\x89PNG\r\n\x1a\n" + str(i).encode())
    out_capped = tmp_path / "out-capped"
    capped = mod.collect_screenshots(many, out_capped, max_images=2)
    assert capped.total_images == 2
    assert capped.truncated is True


def test_collect_deduplicates_retries_and_skips_flaky_expected_skipped_and_relative_json_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Covers nested suites, expected/flaky/skipped statuses, cwd-relative paths, earlier-attempt pruning, and corrupt JSON."""
    mod = _load_module()
    ui_dir = tmp_path / "ui"
    results = ui_dir / "test-results"

    # Test A: two attempts inside the SAME directory -> only `results[:-1]` JSON pruning drops attempt0.png
    a_dir = results / "same-dir-unexpected"
    a_dir.mkdir(parents=True)
    a_old = a_dir / "attempt0.png"
    a_final = a_dir / "attempt1.png"
    a_old.write_bytes(b"\x89PNG\r\n\x1a\na0")
    a_final.write_bytes(b"\x89PNG\r\n\x1a\na1")

    # Test B: flaky test referenced by results_root.parent-relative path from an unrelated cwd
    b_dir = results / "flaky-case"
    b_dir.mkdir(parents=True)
    (b_dir / "test-failed-1.png").write_bytes(b"\x89PNG\r\n\x1a\nb0")

    # Test B2: flaky test referenced via config.rootDir ("../test-results/flaky-rootdir/fail.png")
    b2_dir = results / "flaky-rootdir"
    b2_dir.mkdir(parents=True)
    (b2_dir / "fail.png").write_bytes(b"\x89PNG\r\n\x1a\nb2")
    e2e_root = ui_dir / "e2e"
    e2e_root.mkdir(parents=True)

    # Test C: nested suite with status="expected" and status="skipped"
    c_dir = results / "expected-case"
    c_dir.mkdir(parents=True)
    c_shot = c_dir / "expected.png"
    c_shot.write_bytes(b"\x89PNG\r\n\x1a\nc0")

    d_dir = results / "skipped-case"
    d_dir.mkdir(parents=True)
    d_shot = d_dir / "skipped.png"
    d_shot.write_bytes(b"\x89PNG\r\n\x1a\nd0")

    # Test E: directory-level `-retry1` pair (not in results.json)
    e0 = results / "dir-retry-chromium"
    e1 = results / "dir-retry-chromium-retry1"
    e0.mkdir(parents=True)
    e1.mkdir(parents=True)
    (e0 / "test-failed-1.png").write_bytes(b"\x89PNG\r\n\x1a\ne0")
    (e1 / "test-failed-1.png").write_bytes(b"\x89PNG\r\n\x1a\ne1")

    results_json = results / "results.json"
    results_json.write_text(
        json.dumps(
            {
                "config": {"rootDir": str(e2e_root)},
                "suites": [
                    {
                        "suites": [
                            {
                                "specs": [
                                    {
                                        "tests": [
                                            {
                                                "status": "unexpected",
                                                "results": [
                                                    {"attachments": [{"path": str(a_old)}]},
                                                    {"attachments": [{"path": str(a_final)}]},
                                                ],
                                            },
                                            {
                                                "status": "flaky",
                                                "results": [
                                                    {
                                                        "attachments": [
                                                            {"path": "test-results/flaky-case/test-failed-1.png"}
                                                        ]
                                                    },
                                                    {"attachments": []},
                                                ],
                                            },
                                            {
                                                "status": "flaky",
                                                "results": [
                                                    {
                                                        "attachments": [
                                                            {"path": "../test-results/flaky-rootdir/fail.png"}
                                                        ]
                                                    },
                                                    {"attachments": []},
                                                ],
                                            },
                                            {
                                                "status": "expected",
                                                "results": [{"attachments": [{"path": str(c_shot)}]}],
                                            },
                                            {
                                                "status": "skipped",
                                                "results": [{"attachments": [{"path": str(d_shot)}]}],
                                            },
                                        ]
                                    }
                                ]
                            }
                        ]
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    # Use an UNRELATED cwd so both results_root.parent AND config.rootDir resolution are genuinely exercised
    unrelated_cwd = tmp_path / "elsewhere"
    unrelated_cwd.mkdir()
    monkeypatch.chdir(unrelated_cwd)
    out = tmp_path / "out"
    manifest = mod.collect_screenshots(results, out)
    labels = [s.label for s in manifest.failure_screenshots]
    assert labels == [
        "dir-retry-chromium-retry1/test-failed-1",
        "same-dir-unexpected/attempt1",
    ]

    # Corrupt results.json falls back cleanly without crashing
    results_json.write_text("{corrupt", encoding="utf-8")
    out_corrupt = tmp_path / "out-corrupt"
    m_corrupt = mod.collect_screenshots(results, out_corrupt)
    assert "dir-retry-chromium/test-failed-1" not in [s.label for s in m_corrupt.failure_screenshots]
    assert "dir-retry-chromium-retry1/test-failed-1" in [s.label for s in m_corrupt.failure_screenshots]


def test_collect_refuses_dangerous_output_dir_and_allows_prior_staging_overwrite(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Dangerous output dirs raise ValueError while valid prior staging dirs are cleanly replaced."""
    mod = _load_module()
    results = tmp_path / "test-results"
    results.mkdir()
    src = results / "keep.png"
    src.write_bytes(b"\x89PNG\r\n\x1a\nkeep")

    # 1. output_dir == results_dir
    with pytest.raises(ValueError, match="equals or contains results_dir"):
        mod.collect_screenshots(results, results)
    assert src.is_file()

    # 2. output_dir is ancestor of results_dir
    with pytest.raises(ValueError, match="equals or contains results_dir"):
        mod.collect_screenshots(results, tmp_path)
    assert src.is_file()

    # 3. output_dir is cwd or ancestor of cwd
    parent_cwd = tmp_path / "parent"
    child_cwd = parent_cwd / "child"
    child_cwd.mkdir(parents=True)
    monkeypatch.chdir(child_cwd)
    with pytest.raises(ValueError, match="cwd"):
        mod.collect_screenshots(results, child_cwd)
    with pytest.raises(ValueError, match="cwd"):
        mod.collect_screenshots(results, parent_cwd)

    # 4. output_dir is a symlink
    real_out = tmp_path / "real-out"
    real_out.mkdir()
    sym_out = tmp_path / "sym-out"
    sym_out.symlink_to(real_out, target_is_directory=True)
    with pytest.raises(ValueError, match="symlink"):
        mod.collect_screenshots(results, sym_out)

    # 5. output_dir is a regular file
    file_out = tmp_path / "file-out"
    file_out.write_text("x", encoding="utf-8")
    with pytest.raises(ValueError, match="non-directory"):
        mod.collect_screenshots(results, file_out)

    # 6. output_dir is a non-empty unrelated directory (or has only `images` without `manifest.json`)
    unrelated = tmp_path / "unrelated"
    unrelated.mkdir()
    keep_file = unrelated / "important.txt"
    keep_file.write_text("do not delete", encoding="utf-8")
    with pytest.raises(ValueError, match="does not look like a prior visual-diffs staging dir"):
        mod.collect_screenshots(results, unrelated)
    assert keep_file.is_file()

    images_only = tmp_path / "images-only"
    images_only.mkdir()
    user_img_file = images_only / "images"
    user_img_file.write_text("user file named images", encoding="utf-8")
    with pytest.raises(ValueError, match="does not look like a prior visual-diffs staging dir"):
        mod.collect_screenshots(results, images_only)
    assert user_img_file.is_file()

    manifest_is_dir = tmp_path / "manifest-is-dir"
    (manifest_is_dir / "manifest.json").mkdir(parents=True)
    with pytest.raises(ValueError, match="does not look like a prior visual-diffs staging dir"):
        mod.collect_screenshots(results, manifest_is_dir)
    assert (manifest_is_dir / "manifest.json").is_dir()

    # Symlinked `manifest.json` or symlinked `images` inside output_dir are refused
    real_m = tmp_path / "real-manifest.json"
    real_m.write_text("{}", encoding="utf-8")
    sym_manifest_dir = tmp_path / "sym-manifest-dir"
    sym_manifest_dir.mkdir()
    (sym_manifest_dir / "manifest.json").symlink_to(real_m)
    with pytest.raises(ValueError, match="does not look like a prior visual-diffs staging dir"):
        mod.collect_screenshots(results, sym_manifest_dir)

    sym_images_dir = tmp_path / "sym-images-dir"
    sym_images_dir.mkdir()
    (sym_images_dir / "manifest.json").write_text("{}", encoding="utf-8")
    (sym_images_dir / "images").symlink_to(results, target_is_directory=True)
    with pytest.raises(ValueError, match="does not look like a prior visual-diffs staging dir"):
        mod.collect_screenshots(results, sym_images_dir)

    # 7. Valid prior staging dir (only manifest.json + images/) IS cleanly overwritten
    staged = tmp_path / "staged"
    m1 = mod.collect_screenshots(results, staged)
    assert m1.total_images == 1
    m2 = mod.collect_screenshots(results, staged)
    assert m2.total_images == 1


def test_load_manifest_and_render_sanitize_reconcile_total_and_reject_malformed(tmp_path: Path) -> None:
    """Malformed manifests raise ValueError; hostile labels/paths are sanitized/dropped and total_images reconciled."""
    mod = _load_module()

    bad_json = tmp_path / "bad.json"
    bad_json.write_text("{not valid json", encoding="utf-8")
    with pytest.raises(ValueError, match="Malformed manifest JSON"):
        mod.load_manifest(bad_json)

    list_json = tmp_path / "list.json"
    list_json.write_text("[]", encoding="utf-8")
    with pytest.raises(ValueError, match="JSON object"):
        mod.load_manifest(list_json)

    hostile_manifest = tmp_path / "hostile.json"
    hostile_manifest.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "total_images": 999,  # intentionally bogus; must be reconciled to 2
                "truncated": False,
                "diff_groups": [
                    {
                        "label": "tab|a\n## injected`[x](javascript:alert(1))<!--",
                        "expected": 5,
                        "actual": "../escape.png",
                        "diff": "good-diff.png",
                        "previous": "newline.png\n",
                    },
                    {
                        "label": "all-bad",
                        "expected": "../bad.png",
                        "actual": None,
                        "diff": None,
                    },
                ],
                "failure_screenshots": [
                    {"label": "f](javascript:x)<!--\nnext", "path": "shot-1.png"},
                    {"label": "bad-path", "path": "../traversal.png"},
                ],
            }
        ),
        encoding="utf-8",
    )
    loaded = mod.load_manifest(hostile_manifest)
    assert loaded.total_images == 2
    assert len(loaded.diff_groups) == 1
    assert loaded.diff_groups[0].expected is None
    assert loaded.diff_groups[0].actual is None
    assert loaded.diff_groups[0].previous is None
    assert loaded.diff_groups[0].diff == "good-diff.png"
    assert len(loaded.failure_screenshots) == 1

    # Direct render_markdown defense-in-depth with unsanitized dataclass fields
    unsanitized = mod.VisualDiffManifest(
        schema_version=1,
        total_images=2,
        truncated=False,
        diff_groups=[mod.DiffGroup(label="a|b`c\n<d>[e]", expected="ok.png")],
        failure_screenshots=[mod.FailureScreenshot(label="f](javascript:x)<!--\nline2", path="s.png")],
    )
    md = mod.render_markdown(
        unsanitized,
        run_url="https://example.invalid/run/1",
        base_raw_url="https://raw.example.invalid/sha/pr-1",
    )
    assert "#### `a/b'c d(e)`" in md
    assert "**`f)(javascript:x)!-- line2`**" in md
    assert "[![f)(javascript:x)!-- line2](https://raw.example.invalid/sha/pr-1/s.png)]" in md
    assert "<!--\n" not in md


def test_render_markdown_truncation_overflow_notes_and_details_balance() -> None:
    """Verifies overflow <details>, truncation caps (single & combined), inline_note, and truncated banner."""
    mod = _load_module()

    # 1. Diff section overflow without truncation (12 items > MAX_INLINE_DIFF_GROUPS=10) + banners
    twelve_groups = [
        mod.DiffGroup(label=f"grp-{i}", expected=f"e-{i}.png", actual=f"a-{i}.png", diff=f"d-{i}.png")
        for i in range(12)
    ]
    md_12 = mod.render_markdown(
        mod.VisualDiffManifest(1, 36, True, twelve_groups, []),
        run_url="https://example.invalid/run/0",
        base_raw_url="https://raw.example.invalid/abcdef1234567890/pr-99",
        inline_note="Pinned to branch `visual-diffs`.\nExtra line",
    )
    assert "> Note: Image collection was capped at 200 PNG files." in md_12
    assert "> Pinned to branch `visual-diffs`. Extra line" in md_12
    assert "<details><summary>Show remaining 2 visual diff group(s)</summary>" in md_12
    assert md_12.count("<details>") == 1
    assert md_12.count("</details>") == 1

    # 2. Diff section truncation (400 groups)
    many_groups = [
        mod.DiffGroup(
            label=f"long-suite-name-for-visual-diff-group-index-{i:04d}-overview-tab",
            expected=f"exp-{i:04d}.png",
            actual=f"act-{i:04d}.png",
            diff=f"dif-{i:04d}.png",
        )
        for i in range(400)
    ]
    md_diffs = mod.render_markdown(
        mod.VisualDiffManifest(1, 1200, False, many_groups, []),
        run_url="https://example.invalid/run/1",
        base_raw_url="https://raw.example.invalid/abcdef1234567890/pr-99",
    )
    assert len(md_diffs) <= 65_536
    assert "Truncated remaining" in md_diffs
    assert md_diffs.count("<details>") == 1
    assert md_diffs.count("</details>") == 1

    # 3. Failure screenshots overflow without truncation (10 items > MAX_INLINE_FAILURE_SHOTS=6)
    ten_shots = [mod.FailureScreenshot(label=f"fail-{i}", path=f"fail-{i}.png") for i in range(10)]
    md_ten = mod.render_markdown(
        mod.VisualDiffManifest(1, 10, False, [], ten_shots),
        run_url="https://example.invalid/run/2",
        base_raw_url="https://raw.example.invalid/abcdef1234567890/pr-99",
    )
    assert "<details><summary>Show remaining 4 failure screenshot(s)</summary>" in md_ten
    assert md_ten.count("<details>") == 1
    assert md_ten.count("</details>") == 1

    # 4. Combined diff + failure truncation stays under 65,536 with balanced <details>
    many_shots = [
        mod.FailureScreenshot(
            label=f"long-failure-screenshot-label-for-test-case-number-{i:04d}",
            path=f"failure-shot-{i:04d}.png",
        )
        for i in range(800)
    ]
    md_combined = mod.render_markdown(
        mod.VisualDiffManifest(1, 2000, False, many_groups, many_shots),
        run_url="https://example.invalid/run/3",
        base_raw_url="https://raw.example.invalid/abcdef1234567890/pr-99",
    )
    assert len(md_combined) <= 65_536
    assert md_combined.count("<details>") == md_combined.count("</details>")
    assert "Truncated remaining" in md_combined


def test_render_markdown_without_base_url_omits_inline_images(tmp_path: Path) -> None:
    """Without base_raw_url (e.g. fork/Dependabot PR), links artifacts cleanly without broken image tags."""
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


def test_find_bot_comment_validation_and_slurp(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Sticky comment matcher rejects blank markers / non-lists / bool IDs and ignores human comments."""
    mod = _load_module()
    slurped = [
        [
            {"id": 101, "user": {"login": "octocat"}, "body": "Quoted <!-- fp-visual-diffs --> text"},
            {"id": True, "user": {"login": "github-actions[bot]"}, "body": "<!-- fp-visual-diffs --> bool id"},
            {"id": 102, "user": {"login": "github-actions[bot]"}, "body": "Unrelated bot comment"},
        ],
        [
            {"id": 205, "user": {"login": "github-actions[bot]"}, "body": "<!-- fp-visual-diffs -->\nReport"},
        ],
    ]
    assert mod.find_bot_comment_id(slurped) == 205
    assert mod.find_bot_comment_id([{"id": 101, "user": {"login": "octocat"}, "body": "<!-- fp-visual-diffs -->"}]) is None

    with pytest.raises(ValueError, match="non-empty"):
        mod.find_bot_comment_id(slurped, marker="")
    with pytest.raises(ValueError, match="non-empty"):
        mod.find_bot_comment_id(slurped, marker="   ")
    with pytest.raises(ValueError, match="JSON array"):
        mod.find_bot_comment_id({"not": "a list"})

    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(slurped)))
    assert mod.main(["find-bot-comment"]) == 0
    assert capsys.readouterr().out.strip() == "205"


def test_validators_reject_trailing_newlines_and_github_output_injection(tmp_path: Path) -> None:
    """All regex validators use \\A...\\Z (rejecting trailing \\n) and GITHUB_OUTPUT blocks multiline values."""
    mod = _load_module()

    for bad_prefix in ("pr-0", "pr-1\n", "../main", "other", "pr-1/sub"):
        with pytest.raises(ValueError, match="Invalid visual-diffs prefix"):
            mod._validate_prefix(bad_prefix)
    assert mod._validate_prefix("main") == "main"
    assert mod._validate_prefix("pr-42") == "pr-42"

    for bad_branch in ("visual-diffs\n", "a..b", "a//b", "foo/", "foo.", "foo.lock", "-flag", ""):
        with pytest.raises(ValueError, match="Invalid branch name"):
            mod._validate_branch(bad_branch)
    assert mod._validate_branch("visual-diffs") == "visual-diffs"

    for bad_repo in (
        "org/repo\ninjected=1",
        "no-slash",
        "a/b/c",
        "org/repo\r",
        "../..",
        "org/..",
        "./repo",
        "org/.",
        "-bad/repo",
        "org/-bad",
        "org/a..b",
    ):
        with pytest.raises(ValueError, match="Invalid GitHub repository slug"):
            mod._validate_repo(bad_repo)
    assert mod._validate_repo("org/repo") == "org/repo"

    for bad_remote in ("", "--upload-pack=echo PWNED", "-c", "https://example.invalid/a b", "https://example.invalid/\n"):
        with pytest.raises(ValueError, match="Invalid git remote URL"):
            mod._validate_remote_url(bad_remote)
    assert mod._validate_remote_url("https://github.com/org/repo.git") == "https://github.com/org/repo.git"

    assert mod._validate_manifest_filename("ok.png") == "ok.png"
    assert mod._validate_manifest_filename("ok.png\n") is None

    gh_out = tmp_path / "gh_out.txt"
    with pytest.raises(ValueError, match="multiline"):
        mod._write_github_output(gh_out, {"k": "line1\ninjected=2"})
    with pytest.raises(ValueError, match="multiline"):
        mod._write_github_output(gh_out, {"k": "line1\rinjected=2"})
    for bad_key in ("", "a=b", "a\nb", "a\rb"):
        with pytest.raises(ValueError, match="Invalid GITHUB_OUTPUT key"):
            mod._write_github_output(gh_out, {bad_key: "ok"})


def test_cli_subcommands_collect_render_publish_and_prune(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """CLI end-to-end tests for collect, render-markdown, publish-branch, and prune-branch."""
    mod = _load_module()
    monkeypatch.delenv("GH_TOKEN", raising=False)
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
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
    assert "*(missing)*" in text and "modal" in text

    # Missing manifest -> exit 0; malformed manifest -> exit 1
    assert mod.main(["render-markdown", "--manifest", str(tmp_path / "missing.json")]) == 0
    assert "no visual diff or failure screenshot PNGs were captured" in capsys.readouterr().out
    bad = tmp_path / "corrupt.json"
    bad.write_text("{bad", encoding="utf-8")
    assert mod.main(["render-markdown", "--manifest", str(bad)]) == 1
    assert "Malformed manifest JSON" in capsys.readouterr().err

    # CLI publish-branch + prune-branch against local bare repo
    bare = tmp_path / "cli-remote.git"
    bare.mkdir()
    _git(["init", "--bare"], cwd=bare)

    # Invalid --repo is rejected cleanly (exit 1)
    gh_out = tmp_path / "gh-output.txt"
    assert (
        mod.main(
            [
                "publish-branch",
                "--remote-url",
                str(bare),
                "--prefix",
                "pr-5",
                "--images-dir",
                str(out / "images"),
                "--commit-message",
                "bad repo",
                "--repo",
                "org/repo\ninjected=1",
                "--github-output",
                str(gh_out),
            ]
        )
        == 1
    )
    assert "Invalid GitHub repository slug" in capsys.readouterr().err

    # Valid publish-branch with --repo writes base_raw_url & inline_note
    assert (
        mod.main(
            [
                "publish-branch",
                "--remote-url",
                str(bare),
                "--prefix",
                "pr-5",
                "--images-dir",
                str(out / "images"),
                "--commit-message",
                "cli publish",
                "--repo",
                "org/repo",
                "--github-output",
                str(gh_out),
            ]
        )
        == 0
    )
    sha = capsys.readouterr().out.strip()
    assert len(sha) == 40
    out_text = gh_out.read_text(encoding="utf-8")
    assert f"base_raw_url=https://raw.githubusercontent.com/org/repo/{sha}/pr-5" in out_text

    # Valid publish-branch WITHOUT --repo writes accurate note (not "No PNG screenshots were found")
    gh_out_norepo = tmp_path / "gh-output-norepo.txt"
    assert (
        mod.main(
            [
                "publish-branch",
                "--remote-url",
                str(bare),
                "--prefix",
                "pr-5",
                "--images-dir",
                str(out / "images"),
                "--commit-message",
                "cli publish norepo",
                "--github-output",
                str(gh_out_norepo),
            ]
        )
        == 0
    )
    capsys.readouterr()
    norepo_text = gh_out_norepo.read_text(encoding="utf-8")
    assert "pass --repo" in norepo_text
    assert "No PNG screenshots" not in norepo_text

    # CLI prune-branch deletes pr-5
    assert (
        mod.main(
            [
                "prune-branch",
                "--remote-url",
                str(bare),
                "--prefix",
                "pr-5",
                "--commit-message",
                "cli prune",
            ]
        )
        == 0
    )
    assert capsys.readouterr().out.strip() == "updated"


def test_publish_and_prune_branch_against_real_bare_git_repo(tmp_path: Path) -> None:
    """Covers orphan init, update, symlink-only dir, file-at-prefix, prune, no-op squash, and nested symlink stripping."""
    mod = _load_module()
    bare = tmp_path / "remote.git"
    bare.mkdir()
    _git(["init", "--bare"], cwd=bare)
    # Use file:// URI so Git honors `--depth 2` (plain local paths ignore --depth)
    remote_url = bare.as_uri()

    # Leading-dash remote_url option injection is rejected before invoking git
    with pytest.raises(ValueError, match="Invalid git remote URL"):
        mod.publish_to_branch(
            remote_url="--upload-pack=echo PWNED",
            branch="visual-diffs",
            prefix="pr-1",
            images_dir=tmp_path,
            commit_message="reject flag",
        )

    # Prune on nonexistent branch is a clean no-op
    assert mod.prune_branch(remote_url=remote_url, branch="visual-diffs", prefix="pr-1") is False

    # Mutually exclusive / missing args raise ValueError
    with pytest.raises(ValueError, match="mutually exclusive"):
        mod.prune_branch(remote_url=remote_url, branch="visual-diffs", prefix="pr-1", squash=True)
    with pytest.raises(ValueError, match="requires either"):
        mod.prune_branch(remote_url=remote_url, branch="visual-diffs")

    # Empty or symlink-only images_dir returns None without touching remote
    empty_dir = tmp_path / "empty-imgs"
    empty_dir.mkdir()
    assert (
        mod.publish_to_branch(
            remote_url=remote_url,
            branch="visual-diffs",
            prefix="pr-42",
            images_dir=empty_dir,
            commit_message="empty",
        )
        is None
    )
    sym_only = tmp_path / "sym-only"
    sym_only.mkdir()
    outside = tmp_path / "secret.png"
    outside.write_bytes(b"secret")
    (sym_only / "link.png").symlink_to(outside)
    (sym_only / "subdir").mkdir()
    assert (
        mod.publish_to_branch(
            remote_url=remote_url,
            branch="visual-diffs",
            prefix="pr-42",
            images_dir=sym_only,
            commit_message="sym only",
        )
        is None
    )

    # Symlinked `images_dir` itself is refused (returns None without touching remote)
    real_imgs_dir = tmp_path / "real-imgs-for-symlink"
    real_imgs_dir.mkdir()
    (real_imgs_dir / "a.png").write_bytes(b"\x89PNG\r\n\x1a\na")
    sym_images_dir = tmp_path / "sym-images-dir"
    sym_images_dir.symlink_to(real_imgs_dir, target_is_directory=True)
    assert (
        mod.publish_to_branch(
            remote_url=remote_url,
            branch="visual-diffs",
            prefix="pr-42",
            images_dir=sym_images_dir,
            commit_message="symlinked images_dir",
        )
        is None
    )

    # 1. First run: orphan branch init & push for pr-42
    imgs_42 = tmp_path / "imgs-42"
    imgs_42.mkdir()
    (imgs_42 / "a.png").write_bytes(b"\x89PNG\r\n\x1a\n42a")
    sha1 = mod.publish_to_branch(
        remote_url=remote_url,
        branch="visual-diffs",
        prefix="pr-42",
        images_dir=imgs_42,
        commit_message="pr-42 initial",
    )
    assert sha1 is not None and len(sha1) == 40

    # 2. Second run: shallow clone + add pr-99 without removing pr-42
    imgs_99 = tmp_path / "imgs-99"
    imgs_99.mkdir()
    (imgs_99 / "b.png").write_bytes(b"\x89PNG\r\n\x1a\n99b")
    sha2 = mod.publish_to_branch(
        remote_url=remote_url,
        branch="visual-diffs",
        prefix="pr-99",
        images_dir=imgs_99,
        commit_message="pr-99 initial",
    )
    assert sha2 is not None and sha2 != sha1

    # 3. Identical re-publish returns current SHA without creating an empty commit
    assert (
        mod.publish_to_branch(
            remote_url=remote_url,
            branch="visual-diffs",
            prefix="pr-99",
            images_dir=imgs_99,
            commit_message="pr-99 repeat",
        )
        == sha2
    )

    # 4. Inject nested symlink inside pr-99/, regular files at pr-77 & pr-78, and dangling symlinks at pr-79 & pr-80
    inject_clone = tmp_path / "inject"
    _git(["clone", "--branch", "visual-diffs", remote_url, str(inject_clone)], cwd=tmp_path)
    _git(["config", "user.name", "test"], cwd=inject_clone)
    _git(["config", "user.email", "test@example.invalid"], cwd=inject_clone)
    (inject_clone / "pr-99" / "leak.png").symlink_to(outside)
    (inject_clone / "pr-99" / "in-root-leak.png").symlink_to("b.png")
    (inject_clone / "pr-77").write_text("file-not-dir", encoding="utf-8")
    (inject_clone / "pr-78").write_text("file-not-dir-publish", encoding="utf-8")
    (inject_clone / "pr-79").symlink_to(tmp_path / "nonexistent-dangling-target-prune")
    (inject_clone / "pr-80").symlink_to(tmp_path / "nonexistent-dangling-target-publish")
    _git(["add", "-A"], cwd=inject_clone)
    _git(["commit", "-m", "inject symlinks and files-at-prefix"], cwd=inject_clone)
    _git(["push", "origin", "HEAD:refs/heads/visual-diffs"], cwd=inject_clone)

    # prune_branch safely removes both regular file (pr-77) and dangling symlink (pr-79) at prefix
    assert (
        mod.prune_branch(
            remote_url=remote_url,
            branch="visual-diffs",
            prefix="pr-77",
            commit_message="remove file-at-prefix",
        )
        is True
    )
    assert (
        mod.prune_branch(
            remote_url=remote_url,
            branch="visual-diffs",
            prefix="pr-79",
            commit_message="remove dangling-symlink-at-prefix",
        )
        is True
    )

    # publish_to_branch safely replaces both regular file (pr-78) and dangling symlink (pr-80) at prefix
    assert (
        mod.publish_to_branch(
            remote_url=remote_url,
            branch="visual-diffs",
            prefix="pr-78",
            images_dir=imgs_99,
            commit_message="replace file-at-prefix",
        )
        is not None
    )
    assert (
        mod.publish_to_branch(
            remote_url=remote_url,
            branch="visual-diffs",
            prefix="pr-80",
            images_dir=imgs_99,
            commit_message="replace dangling-symlink-at-prefix",
        )
        is not None
    )

    # 5. Weekly squash compacts history to 1 commit, drops pr-42, AND strips nested symlink pr-99/leak.png
    assert (
        mod.prune_branch(
            remote_url=remote_url,
            branch="visual-diffs",
            squash=True,
            keep_prefixes={"main", "pr-99"},
            commit_message="weekly squash",
        )
        is True
    )
    assert int(_git(["rev-list", "--count", "visual-diffs"], cwd=bare).stdout.strip()) == 1
    tree_after_squash = _git(["ls-tree", "-r", "--name-only", "visual-diffs"], cwd=bare).stdout.splitlines()
    assert tree_after_squash == ["pr-99/b.png"]
    squashed_sha = _git(["rev-parse", "visual-diffs"], cwd=bare).stdout.strip()

    # 6. Running squash again on an already-1-commit clean branch is a NO-OP (preserves pinned SHA!)
    assert (
        mod.prune_branch(
            remote_url=remote_url,
            branch="visual-diffs",
            squash=True,
            keep_prefixes={"main", "pr-99"},
            commit_message="noop squash",
        )
        is False
    )
    assert _git(["rev-parse", "visual-diffs"], cwd=bare).stdout.strip() == squashed_sha

    # 6b. Two-commit branch where ALL prefixes are kept MUST still compact 2 -> 1 (verifies --depth 2!)
    imgs_99_v2 = tmp_path / "imgs-99-v2"
    imgs_99_v2.mkdir()
    (imgs_99_v2 / "b.png").write_bytes(b"\x89PNG\r\n\x1a\n99b-updated")
    mod.publish_to_branch(
        remote_url=remote_url,
        branch="visual-diffs",
        prefix="pr-99",
        images_dir=imgs_99_v2,
        commit_message="pr-99 second commit",
    )
    assert int(_git(["rev-list", "--count", "visual-diffs"], cwd=bare).stdout.strip()) == 2
    assert (
        mod.prune_branch(
            remote_url=remote_url,
            branch="visual-diffs",
            squash=True,
            keep_prefixes={"main", "pr-99"},
            commit_message="compact 2->1 with all prefixes kept",
        )
        is True
    )
    assert int(_git(["rev-list", "--count", "visual-diffs"], cwd=bare).stdout.strip()) == 1

    # 7. Deleting the last remaining prefix writes `.gitkeep` so the branch stays valid
    assert (
        mod.prune_branch(
            remote_url=remote_url,
            branch="visual-diffs",
            prefix="pr-99",
            commit_message="delete last prefix",
        )
        is True
    )
    assert _git(["ls-tree", "-r", "--name-only", "visual-diffs"], cwd=bare).stdout.splitlines() == [".gitkeep"]

    # 8. Squash with empty keep_prefixes writes `.gitkeep` (and compacts from 2 commits -> 1)
    assert (
        mod.prune_branch(
            remote_url=remote_url,
            branch="visual-diffs",
            squash=True,
            keep_prefixes=set(),
            commit_message="empty squash",
        )
        is True
    )
    assert int(_git(["rev-list", "--count", "visual-diffs"], cwd=bare).stdout.strip()) == 1
    assert _git(["ls-tree", "-r", "--name-only", "visual-diffs"], cwd=bare).stdout.splitlines() == [".gitkeep"]

    # 9. Single-commit branch with all prefixes kept PLUS a nested symlink MUST still squash & strip it
    bare_sym = tmp_path / "remote-1commit-sym.git"
    bare_sym.mkdir()
    _git(["init", "--bare"], cwd=bare_sym)
    seed_sym = tmp_path / "seed-sym"
    seed_sym.mkdir()
    _git(["init", "-b", "visual-diffs"], cwd=seed_sym)
    _git(["remote", "add", "origin", bare_sym.as_uri()], cwd=seed_sym)
    _git(["config", "user.name", "test"], cwd=seed_sym)
    _git(["config", "user.email", "test@example.invalid"], cwd=seed_sym)
    (seed_sym / "main").mkdir()
    (seed_sym / "main" / "ok.png").write_bytes(b"\x89PNG\r\n\x1a\nok")
    (seed_sym / "main" / "nested-leak.png").symlink_to(outside)
    _git(["add", "-A"], cwd=seed_sym)
    _git(["commit", "-m", "single commit with nested symlink"], cwd=seed_sym)
    _git(["push", "origin", "HEAD:refs/heads/visual-diffs"], cwd=seed_sym)

    assert int(_git(["rev-list", "--count", "visual-diffs"], cwd=bare_sym).stdout.strip()) == 1
    assert (
        mod.prune_branch(
            remote_url=bare_sym.as_uri(),
            branch="visual-diffs",
            squash=True,
            keep_prefixes={"main"},
            commit_message="strip nested symlink on 1-commit branch",
        )
        is True
    )
    assert _git(["ls-tree", "-r", "--name-only", "visual-diffs"], cwd=bare_sym).stdout.splitlines() == ["main/ok.png"]

    # 10. Single-commit branch containing a `.gitkeep/` DIRECTORY (not regular file) must still squash & replace it
    bare_gk = tmp_path / "remote-gitkeep-dir.git"
    bare_gk.mkdir()
    _git(["init", "--bare"], cwd=bare_gk)
    seed_gk = tmp_path / "seed-gk"
    seed_gk.mkdir()
    _git(["init", "-b", "visual-diffs"], cwd=seed_gk)
    _git(["remote", "add", "origin", bare_gk.as_uri()], cwd=seed_gk)
    _git(["config", "user.name", "test"], cwd=seed_gk)
    _git(["config", "user.email", "test@example.invalid"], cwd=seed_gk)
    (seed_gk / ".gitkeep").mkdir()
    (seed_gk / ".gitkeep" / "junk.txt").write_text("junk", encoding="utf-8")
    _git(["add", "-A"], cwd=seed_gk)
    _git(["commit", "-m", "gitkeep dir"], cwd=seed_gk)
    _git(["push", "origin", "HEAD:refs/heads/visual-diffs"], cwd=seed_gk)

    assert (
        mod.prune_branch(
            remote_url=bare_gk.as_uri(),
            branch="visual-diffs",
            squash=True,
            keep_prefixes={"main"},
            commit_message="replace gitkeep dir with file",
        )
        is True
    )
    assert _git(["ls-tree", "-r", "--name-only", "visual-diffs"], cwd=bare_gk).stdout.splitlines() == [".gitkeep"]


def test_publish_and_prune_retries_exhaustion_and_ls_remote_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Covers push-race retry (publish & squash force-with-lease), retry exhaustion, and exit-128 ls-remote."""
    mod = _load_module()
    bare = tmp_path / "remote.git"
    bare.mkdir()
    _git(["init", "--bare"], cwd=bare)
    remote_url = bare.as_uri()

    imgs = tmp_path / "imgs"
    imgs.mkdir()
    (imgs / "x.png").write_bytes(b"\x89PNG\r\n\x1a\nx")

    mod.publish_to_branch(
        remote_url=remote_url,
        branch="visual-diffs",
        prefix="main",
        images_dir=imgs,
        commit_message="seed",
    )

    orig_run_git = mod._run_git
    push_calls = 0

    def flaky_push_once(args: list[str], *, cwd: Path | None, env: dict[str, str], secrets: list[str]) -> Any:
        nonlocal push_calls
        if args and args[0] == "push":
            push_calls += 1
            if push_calls == 1:
                return subprocess.CompletedProcess(args=args, returncode=1, stdout="", stderr="non-fast-forward")
        return orig_run_git(args, cwd=cwd, env=env, secrets=secrets)

    monkeypatch.setattr(mod, "_run_git", flaky_push_once)
    sha = mod.publish_to_branch(
        remote_url=remote_url,
        branch="visual-diffs",
        prefix="pr-7",
        images_dir=imgs,
        commit_message="retry test",
        max_retries=3,
    )
    assert sha is not None and push_calls == 2

    # Squash `--force-with-lease` race retry
    push_calls = 0
    assert (
        mod.prune_branch(
            remote_url=remote_url,
            branch="visual-diffs",
            squash=True,
            keep_prefixes={"main"},
            commit_message="squash retry",
            max_retries=3,
        )
        is True
    )
    assert push_calls == 2

    # Retry exhaustion raises RuntimeError
    def always_fail_push(args: list[str], *, cwd: Path | None, env: dict[str, str], secrets: list[str]) -> Any:
        if args and args[0] == "push":
            return subprocess.CompletedProcess(args=args, returncode=1, stdout="", stderr="rejected")
        return orig_run_git(args, cwd=cwd, env=env, secrets=secrets)

    monkeypatch.setattr(mod, "_run_git", always_fail_push)
    with pytest.raises(RuntimeError, match="git push failed after 2 attempt"):
        mod.publish_to_branch(
            remote_url=remote_url,
            branch="visual-diffs",
            prefix="pr-9",
            images_dir=imgs,
            commit_message="exhaust",
            max_retries=2,
        )

    # Auth/network error (invalid remote path -> exit 128) raises RuntimeError, NOT orphan init
    monkeypatch.setattr(mod, "_run_git", orig_run_git)
    with pytest.raises(RuntimeError, match="git ls-remote failed with exit"):
        mod.publish_to_branch(
            remote_url=str(tmp_path / "missing-remote.git"),
            branch="visual-diffs",
            prefix="pr-8",
            images_dir=imgs,
            commit_message="should fail",
        )


def test_git_env_masks_token_and_strips_inherited_git_vars(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Git auth injects via GIT_CONFIG_* env vars, emits ::add-mask::, and strips inherited GIT_* vars."""
    mod = _load_module()
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GIT_DIR", "/tmp/poison-git-dir")
    monkeypatch.setenv("GIT_WORK_TREE", "/tmp/poison-work-tree")
    monkeypatch.setenv("GIT_CONFIG_KEY_1", "core.sshCommand")
    monkeypatch.setenv("GIT_CONFIG_VALUE_1", "bad")

    env, secrets = mod._git_env_and_mask("ghs_synthetic_test_token_123")
    out = capsys.readouterr().out
    assert "::add-mask::" in out
    assert "GIT_DIR" not in env
    assert "GIT_WORK_TREE" not in env
    assert "GIT_CONFIG_KEY_1" not in env
    assert "GIT_CONFIG_VALUE_1" not in env
    assert env["GIT_CONFIG_COUNT"] == "1"
    assert env["GIT_CONFIG_KEY_0"] == "http.https://github.com/.extraheader"
    assert env["GIT_CONFIG_VALUE_0"].startswith("AUTHORIZATION: basic ")
    assert "ghs_synthetic_test_token_123" in secrets
    assert mod._redact("failed with ghs_synthetic_test_token_123", secrets) == "failed with ***"
