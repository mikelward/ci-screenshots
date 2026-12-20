#!/usr/bin/env python3
"""Unit tests for post_screenshot_diff.py."""

from __future__ import annotations

import io
import subprocess
import tempfile
import unittest
from pathlib import Path
from PIL import Image

import post_screenshot_diff as mod


def _png(width: int, height: int, color: tuple[int, int, int], patch: tuple[int, int, int, int, tuple[int, int, int]] | None = None) -> bytes:
    img = Image.new("RGB", (width, height), color)
    if patch is not None:
        x0, y0, x1, y1, pcolor = patch
        px = img.load()
        for y in range(y0, y1):
            for x in range(x0, x1):
                px[x, y] = pcolor
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


class PostScreenshotDiffTest(unittest.TestCase):
    def test_normalize_snapshot_dir_accepts_relative_paths_and_rejects_traversal(self) -> None:
        self.assertEqual(mod.normalize_snapshot_dir("apps/android/app/snapshots"), "apps/android/app/snapshots/")
        self.assertEqual(mod.normalize_snapshot_dir("app/src/test/snapshots/images/"), "app/src/test/snapshots/images/")
        for bad in ("", "   ", "/abs/path", "../escape", "a/../..", "a\\b", "."):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    mod.normalize_snapshot_dir(bad)

    def test_object_key_prefixes_with_repo_name_and_pr_number(self) -> None:
        key = mod.object_key("example/my-app", "42", b"png-bytes")
        self.assertTrue(key.startswith("my-app/pr-42/"))
        self.assertTrue(key.endswith(".png"))
        self.assertEqual(len(key.rsplit("/", 1)[1]), 32 + 4)

    def test_build_diff_composite_counts_changed_pixels_and_builds_three_panels(self) -> None:
        before = _png(100, 80, (255, 255, 255))
        after = _png(100, 80, (255, 255, 255), patch=(10, 10, 20, 15, (0, 0, 0)))

        summary = mod.build_diff_composite(before, after, panel_max_width=100)
        self.assertEqual(summary.changed_pixels, 50)
        out = Image.open(io.BytesIO(summary.composite_png))
        self.assertEqual(out.size, (100 * 3 + mod.PANEL_GAP * 2, 80))
        px = out.load()
        self.assertEqual(px[200 + mod.PANEL_GAP * 2 + 12, 12], mod.DIFF_HIGHLIGHT)

    def test_format_comment_uploads_to_r2_and_embeds_inline_images(self) -> None:
        before = _png(40, 40, (240, 240, 240))
        after = _png(40, 40, (240, 240, 240), patch=(0, 0, 5, 4, (10, 10, 10)))
        added = _png(40, 40, (200, 220, 240))
        removed = _png(40, 40, (240, 200, 200))
        uploaded: list[tuple[str, int]] = []

        def fake_upload(key: str, data: bytes) -> str:
            uploaded.append((key, len(data)))
            return f"https://example.r2.dev/{key}"

        body = mod.format_comment(
            repo_slug="example/app",
            pr_number="42",
            head_sha="abcdef1234567890",
            entries=[
                ("M", "apps/android/app/snapshots/home.png"),
                ("A", "apps/android/app/snapshots/new.png"),
                ("D", "apps/android/app/snapshots/old.png"),
            ],
            read_before=lambda p: removed if p.endswith("old.png") else before,
            read_after=lambda p: after if p.endswith("home.png") else added,
            uploader=fake_upload,
        )

        self.assertTrue(body.startswith(mod.MARKER))
        self.assertEqual(len(uploaded), 3)
        self.assertIn("20 px changed — Before | After | Diff", body)
        self.assertIn("**Added — [`new.png`]", body)
        self.assertIn("**Removed — [`old.png`]", body)
        self.assertIn('<img src="https://example.r2.dev/app/pr-42/', body)
        self.assertNotIn("/raw/", body)

    def test_format_comment_without_r2_falls_back_to_summary_table_with_no_broken_imgs(self) -> None:
        before = _png(40, 40, (240, 240, 240))
        after = _png(40, 40, (240, 240, 240), patch=(0, 0, 3, 4, (0, 0, 0)))

        body = mod.format_comment(
            repo_slug="example/app",
            pr_number="42",
            head_sha="abcdef1234567890",
            entries=[
                ("M", "apps/android/app/snapshots/home.png"),
                ("D", "apps/android/app/snapshots/old.png"),
            ],
            read_before=lambda _: before,
            read_after=lambda _: after,
            uploader=None,
        )

        self.assertIn("| [`home.png`]", body)
        self.assertIn("12 px", body)
        self.assertIn("| [`old.png`](https://github.com/example/app/pull/42/files#diff-", body)
        self.assertIn("| Removed | — |", body)
        self.assertNotIn("<img ", body)

    def test_format_comment_degrades_gracefully_on_upload_error(self) -> None:
        before = _png(40, 40, (240, 240, 240))
        after = _png(40, 40, (240, 240, 240), patch=(0, 0, 2, 2, (0, 0, 0)))
        warnings: list[str] = []

        def failing_upload(_key: str, _data: bytes) -> str:
            raise RuntimeError("boom")

        body = mod.format_comment(
            repo_slug="example/app",
            pr_number="42",
            head_sha="abcdef1234567890",
            entries=[("M", "apps/android/app/snapshots/home.png")],
            read_before=lambda _: before,
            read_after=lambda _: after,
            uploader=failing_upload,
            warn=warnings.append,
        )

        self.assertEqual(len(warnings), 1)
        self.assertIn("preview upload failed", body)
        self.assertNotIn("<img ", body)

    def test_format_comment_stops_uploading_after_first_failure(self) -> None:
        before = _png(40, 40, (240, 240, 240))
        after = _png(40, 40, (240, 240, 240), patch=(0, 0, 2, 2, (0, 0, 0)))
        attempts = 0

        def failing_upload(_key: str, _data: bytes) -> str:
            nonlocal attempts
            attempts += 1
            raise TimeoutError("timed out")

        body = mod.format_comment(
            repo_slug="example/app",
            pr_number="42",
            head_sha="abcdef1234567890",
            entries=[
                ("M", "apps/android/app/snapshots/first.png"),
                ("M", "apps/android/app/snapshots/second.png"),
                ("A", "apps/android/app/snapshots/third.png"),
            ],
            read_before=lambda _: before,
            read_after=lambda _: after,
            uploader=failing_upload,
            warn=lambda _: None,
        )

        self.assertEqual(attempts, 1)
        self.assertIn("first.png", body)
        self.assertIn("second.png", body)
        self.assertIn("third.png", body)
        self.assertNotIn("<img ", body)

    def test_format_comment_stops_uploading_when_budget_exceeded(self) -> None:
        before = _png(40, 40, (240, 240, 240))
        after = _png(40, 40, (240, 240, 240), patch=(0, 0, 2, 2, (0, 0, 0)))
        now = [0.0]
        attempts = 0
        warnings: list[str] = []

        def slow_upload(key: str, _data: bytes) -> str:
            nonlocal attempts
            attempts += 1
            now[0] += 95.0
            return f"https://example.r2.dev/{key}"

        body = mod.format_comment(
            repo_slug="example/app",
            pr_number="42",
            head_sha="abcdef1234567890",
            entries=[
                ("M", "apps/android/app/snapshots/first.png"),
                ("M", "apps/android/app/snapshots/second.png"),
            ],
            read_before=lambda _: before,
            read_after=lambda _: after,
            uploader=slow_upload,
            warn=warnings.append,
            clock=lambda: now[0],
            upload_budget_seconds=90.0,
        )

        self.assertEqual(attempts, 1)
        self.assertEqual(len(warnings), 1)
        self.assertIn("https://example.r2.dev/app/pr-42/", body)
        self.assertIn("second.png", body)
        self.assertIn("upload time budget exceeded", body)

    def test_r2_config_requires_all_four_fields(self) -> None:
        self.assertIsNone(mod.R2Config.from_env({}))
        self.assertIsNone(
            mod.R2Config.from_env(
                {
                    "SCREENSHOT_DIFF_R2_ACCOUNT_ID": "acct",
                    "SCREENSHOT_DIFF_R2_TOKEN": "tok",
                    "SCREENSHOT_DIFF_R2_BUCKET": "bkt",
                }
            )
        )
        cfg = mod.R2Config.from_env(
            {
                "SCREENSHOT_DIFF_R2_ACCOUNT_ID": "acct",
                "SCREENSHOT_DIFF_R2_TOKEN": "tok",
                "SCREENSHOT_DIFF_R2_BUCKET": "bkt",
                "SCREENSHOT_DIFF_R2_PUBLIC_URL": "https://example.r2.dev/",
            }
        )
        assert cfg is not None
        self.assertEqual(cfg.public_url, "https://example.r2.dev")

    def test_list_snapshot_changes_includes_added_modified_and_removed_pngs_under_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            env = {
                "GIT_AUTHOR_NAME": "Test",
                "GIT_AUTHOR_EMAIL": "test@example.com",
                "GIT_COMMITTER_NAME": "Test",
                "GIT_COMMITTER_EMAIL": "test@example.com",
            }
            subprocess.run(["git", "init", "-q"], cwd=repo, check=True, env=env)
            snap_dir = repo / "app/snapshots"
            snap_dir.mkdir(parents=True)
            (snap_dir / "keep.png").write_bytes(_png(10, 10, (10, 10, 10)))
            (snap_dir / "remove.png").write_bytes(_png(10, 10, (20, 20, 20)))
            (snap_dir / "README.txt").write_text("v1\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=repo, check=True, env=env)
            subprocess.run(["git", "commit", "-q", "-m", "base"], cwd=repo, check=True, env=env)
            base_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()

            (snap_dir / "keep.png").write_bytes(_png(10, 10, (90, 90, 90)))
            (snap_dir / "added.png").write_bytes(_png(10, 10, (30, 30, 30)))
            (snap_dir / "remove.png").unlink()
            (snap_dir / "README.txt").write_text("v2\n", encoding="utf-8")
            (repo / "other.png").write_bytes(_png(10, 10, (40, 40, 40)))
            subprocess.run(["git", "add", "-A"], cwd=repo, check=True, env=env)
            subprocess.run(["git", "commit", "-q", "-m", "head"], cwd=repo, check=True, env=env)

            entries = mod.list_snapshot_changes(repo, base_sha, "app/snapshots")
            self.assertEqual(
                entries,
                [
                    ("A", "app/snapshots/added.png"),
                    ("M", "app/snapshots/keep.png"),
                    ("D", "app/snapshots/remove.png"),
                ],
            )


if __name__ == "__main__":
    unittest.main()
