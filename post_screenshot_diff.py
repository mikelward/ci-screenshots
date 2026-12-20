#!/usr/bin/env python3
"""Post or update a PR comment with inline screenshot diffs uploaded to Cloudflare R2.

Private GitHub repositories cannot reliably embed repo-relative ``github.com/<repo>/raw/<sha>/...``
images in PR comments (especially on GitHub Mobile and strict-cookie browsers). When R2 credentials
are configured, this script builds a 3-panel Before / After / Diff composite PNG for each modified
screenshot (and uploads added screenshots directly) to an R2 bucket under content-addressed
unguessable keys (``<repo>/pr-<n>/<sha256[:32]>.png``), then embeds the public HTTPS URLs in the
``<!-- screenshot-diff -->`` PR comment. If R2 is not configured (or an upload fails), it degrades
gracefully to a pixel-diff summary table with direct links to GitHub's native Files Changed image
diff — never posting broken ``<img>`` tags.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import posixpath
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from PIL import Image, ImageChops

MARKER = "<!-- screenshot-diff -->"
MAX_EMBED = 20
PANEL_MAX_WIDTH = 360
PANEL_GAP = 8
GAP_COLOR = (32, 32, 32)
DIFF_HIGHLIGHT = (255, 0, 0)
UPLOAD_TIMEOUT_SECONDS = 30
UPLOAD_TOTAL_BUDGET_SECONDS = 90.0
CACHE_CONTROL = "public, max-age=604800, immutable"
USER_AGENT = "ci-screenshots/1"


@dataclass(frozen=True)
class R2Config:
    account_id: str
    token: str
    bucket: str
    public_url: str

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> "R2Config | None":
        src = env if env is not None else os.environ
        account_id = src.get("SCREENSHOT_DIFF_R2_ACCOUNT_ID", "").strip()
        token = src.get("SCREENSHOT_DIFF_R2_TOKEN", "").strip()
        bucket = src.get("SCREENSHOT_DIFF_R2_BUCKET", "").strip()
        public_url = src.get("SCREENSHOT_DIFF_R2_PUBLIC_URL", "").strip().rstrip("/")
        if not (account_id and token and bucket and public_url):
            return None
        return cls(account_id=account_id, token=token, bucket=bucket, public_url=public_url)


@dataclass(frozen=True)
class DiffSummary:
    changed_pixels: int
    composite_png: bytes


def normalize_snapshot_dir(raw: str) -> str:
    """Validate and normalize a repo-relative snapshot directory path."""
    cleaned = raw.strip()
    if not cleaned:
        raise ValueError("SCREENSHOT_DIFF_DIR must not be empty")
    if cleaned.startswith("/") or "\\" in cleaned:
        raise ValueError(f"SCREENSHOT_DIFF_DIR must be a relative POSIX path: {raw!r}")
    normalized = posixpath.normpath(cleaned)
    if normalized in (".", "..") or normalized.startswith("../") or "/../" in f"/{normalized}/":
        raise ValueError(f"SCREENSHOT_DIFF_DIR must stay inside the repository: {raw!r}")
    return normalized.rstrip("/") + "/"


def _scale_to_width(image: Image.Image, max_width: int) -> Image.Image:
    if image.width <= max_width:
        return image
    height = max(1, round(image.height * (max_width / image.width)))
    return image.resize((max_width, height), Image.Resampling.LANCZOS)


def build_diff_composite(before_png: bytes, after_png: bytes, panel_max_width: int = PANEL_MAX_WIDTH) -> DiffSummary:
    """Return changed pixel count and a 3-panel Before | After | Diff PNG."""
    before = Image.open(io.BytesIO(before_png)).convert("RGB")
    after = Image.open(io.BytesIO(after_png)).convert("RGB")

    width = max(before.width, after.width)
    height = max(before.height, after.height)
    if before.size != (width, height):
        padded = Image.new("RGB", (width, height), GAP_COLOR)
        padded.paste(before, (0, 0))
        before = padded
    if after.size != (width, height):
        padded = Image.new("RGB", (width, height), GAP_COLOR)
        padded.paste(after, (0, 0))
        after = padded

    diff = ImageChops.difference(before, after)
    diff_overlay = after.copy()
    dpx = diff.load()
    opx = diff_overlay.load()
    changed = 0
    for y in range(height):
        for x in range(width):
            if dpx[x, y] != (0, 0, 0):
                changed += 1
                opx[x, y] = DIFF_HIGHLIGHT

    panels = [
        _scale_to_width(before, panel_max_width),
        _scale_to_width(after, panel_max_width),
        _scale_to_width(diff_overlay, panel_max_width),
    ]
    out_w = sum(p.width for p in panels) + PANEL_GAP * (len(panels) - 1)
    out_h = max(p.height for p in panels)
    composite = Image.new("RGB", (out_w, out_h), GAP_COLOR)
    x_offset = 0
    for panel in panels:
        composite.paste(panel, (x_offset, 0))
        x_offset += panel.width + PANEL_GAP

    buf = io.BytesIO()
    composite.save(buf, format="PNG", optimize=True)
    return DiffSummary(changed_pixels=changed, composite_png=buf.getvalue())


def object_key(repo_slug: str, pr_number: str, payload: bytes) -> str:
    repo_name = repo_slug.strip().split("/")[-1]
    if not repo_name:
        raise ValueError(f"Invalid repository slug: {repo_slug!r}")
    digest = hashlib.sha256(payload).hexdigest()[:32]
    return f"{repo_name}/pr-{pr_number}/{digest}.png"


def upload_to_r2(config: R2Config, key: str, payload: bytes) -> str:
    """Upload PNG bytes to Cloudflare R2 via the Cloudflare REST API and return the public URL."""
    quoted_key = urllib.parse.quote(key, safe="/")
    url = (
        f"https://api.cloudflare.com/client/v4/accounts/{urllib.parse.quote(config.account_id, safe='')}"
        f"/r2/buckets/{urllib.parse.quote(config.bucket, safe='')}/objects/{quoted_key}"
    )
    req = urllib.request.Request(
        url,
        data=payload,
        method="PUT",
        headers={
            "Authorization": f"Bearer {config.token}",
            "Content-Type": "image/png",
            "Cache-Control": CACHE_CONTROL,
            "User-Agent": USER_AGENT,
        },
    )
    with urllib.request.urlopen(req, timeout=UPLOAD_TIMEOUT_SECONDS) as resp:
        if resp.status < 200 or resp.status >= 300:
            raise RuntimeError(f"R2 upload returned HTTP {resp.status}")
    return f"{config.public_url}/{quoted_key}"


def _git(*args: str, repo: Path, binary: bool = False) -> bytes | str:
    proc = subprocess.run(
        ["git", *args],
        cwd=repo,
        check=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    return proc.stdout if binary else proc.stdout.decode("utf-8")


def list_snapshot_changes(repo: Path, base_sha: str, snapshot_dir: str) -> list[tuple[str, str]]:
    normalized_dir = normalize_snapshot_dir(snapshot_dir)
    out = _git(
        "-c",
        "core.quotepath=false",
        "diff",
        "--no-renames",
        "--name-status",
        base_sha,
        "HEAD",
        "--",
        normalized_dir,
        repo=repo,
    )
    assert isinstance(out, str)
    entries: list[tuple[str, str]] = []
    for line in out.splitlines():
        if not line:
            continue
        parts = line.split("\t", 1)
        if len(parts) == 2 and parts[0] in ("A", "M", "D") and parts[1].lower().endswith(".png"):
            entries.append((parts[0], parts[1]))
    return entries


def _error_detail(exc: Exception) -> str:
    if isinstance(exc, urllib.error.HTTPError):
        return f"HTTP {exc.code}"
    return type(exc).__name__


def format_comment(
    repo_slug: str,
    pr_number: str,
    head_sha: str,
    entries: list[tuple[str, str]],
    read_before: Callable[[str], bytes],
    read_after: Callable[[str], bytes],
    uploader: Callable[[str, bytes], str] | None,
    warn: Callable[[str], None] = lambda msg: print(f"::warning::{msg}", file=sys.stderr),
    clock: Callable[[], float] = time.monotonic,
    upload_budget_seconds: float = UPLOAD_TOTAL_BUDGET_SECONDS,
) -> str:
    files_url = f"https://github.com/{repo_slug}/pull/{pr_number}/files"
    lines = [
        MARKER,
        "## Screenshot diffs",
        "",
        f"Auto-posted by CI for `{head_sha[:7]}`; each caption opens the native GitHub diff.",
    ]
    if uploader is None:
        lines.append("")
        lines.append("_Inline previews disabled (R2 secrets not configured); use each link for GitHub's native image diff._")
        lines.append("")
        lines.append("| File | Change | Changed pixels |")
        lines.append("| --- | --- | --- |")

    upload_started_at = clock() if uploader is not None else 0.0
    uploads_aborted_reason: str | None = None

    def try_upload(kind: str, name: str, key: str, payload: bytes) -> str | None:
        nonlocal uploads_aborted_reason
        if uploader is None or uploads_aborted_reason is not None:
            return None
        if clock() - upload_started_at >= upload_budget_seconds:
            uploads_aborted_reason = "upload time budget exceeded"
            warn(f"R2 upload budget ({upload_budget_seconds:.0f}s) exceeded; skipping remaining inline previews")
            return None
        try:
            return uploader(key, payload)
        except Exception as exc:  # noqa: BLE001 - degrade gracefully and bound total upload time
            detail = _error_detail(exc)
            uploads_aborted_reason = "preview upload failed"
            warn(f"R2 upload failed for {kind} screenshot {name}: {detail}; skipping remaining inline previews")
            return None

    for index, (status, path) in enumerate(entries, start=1):
        if index > MAX_EMBED:
            lines.append("")
            lines.append(f"_…truncated: {len(entries)} changed screenshots (showing first {MAX_EMBED})._")
            break
        name = Path(path).name
        anchor = hashlib.sha256(path.encode("utf-8")).hexdigest()
        diff_link = f"[`{name}`]({files_url}#diff-{anchor})"

        if status == "A":
            if uploader is None:
                lines.append(f"| {diff_link} | Added | — |")
                continue
            after_bytes = read_after(path)
            url = try_upload("added", name, object_key(repo_slug, pr_number, after_bytes), after_bytes)
            if url is not None:
                lines.extend(["", f"**Added — {diff_link}**", "", f'<img src="{url}" width="320">'])
            else:
                reason = uploads_aborted_reason or "preview upload failed"
                lines.extend(["", f"**Added — {diff_link}** _({reason})_"])
        elif status == "D":
            if uploader is None:
                lines.append(f"| {diff_link} | Removed | — |")
                continue
            before_bytes = read_before(path)
            url = try_upload("removed", name, object_key(repo_slug, pr_number, before_bytes), before_bytes)
            if url is not None:
                lines.extend(["", f"**Removed — {diff_link}**", "", f'<img src="{url}" width="320">'])
            else:
                reason = uploads_aborted_reason or "preview upload failed"
                lines.extend(["", f"**Removed — {diff_link}** _({reason})_"])
        else:
            summary = build_diff_composite(read_before(path), read_after(path))
            px_label = f"{summary.changed_pixels:,} px"
            if uploader is None:
                lines.append(f"| {diff_link} | Changed | {px_label} |")
                continue
            url = try_upload("changed", name, object_key(repo_slug, pr_number, summary.composite_png), summary.composite_png)
            if url is not None:
                lines.extend(
                    [
                        "",
                        f"**Changed — {diff_link}** ({px_label} changed — Before | After | Diff)",
                        "",
                        f'<img src="{url}" width="720">',
                    ]
                )
            else:
                reason = uploads_aborted_reason or "preview upload failed"
                lines.extend(["", f"**Changed — {diff_link}** ({px_label} changed — _{reason}_)"])

    return "\n".join(lines) + "\n"


def _gh_api(*args: str, input_text: str | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["gh", "api", *args],
        input=input_text,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )


def _find_existing_comments(repo_slug: str, pr_number: str) -> list[int] | None:
    proc = _gh_api(
        "--paginate",
        f"repos/{repo_slug}/issues/{pr_number}/comments?per_page=100",
        "--jq",
        f'.[] | select((.body // "") | startswith("{MARKER}")) | .id',
    )
    if proc.returncode != 0:
        return None
    ids: list[int] = []
    for line in proc.stdout.splitlines():
        line = line.strip()
        if line.isdigit():
            ids.append(int(line))
    return ids


def main() -> int:
    repo = Path(os.environ.get("SCREENSHOT_DIFF_REPO", ".")).resolve()
    repo_slug = os.environ["GITHUB_REPOSITORY"]
    base_ref = os.environ["GITHUB_BASE_REF"]
    pr_number = os.environ["PR_NUMBER"].strip()
    if not pr_number.isdigit():
        raise ValueError(f"PR_NUMBER must be digits, got {pr_number!r}")
    snapshot_dir = normalize_snapshot_dir(os.environ["SCREENSHOT_DIFF_DIR"])

    base_sha = str(_git("merge-base", "HEAD", f"origin/{base_ref}", repo=repo)).strip()
    head_sha = str(_git("rev-parse", "HEAD", repo=repo)).strip()
    entries = list_snapshot_changes(repo, base_sha, snapshot_dir)

    existing = _find_existing_comments(repo_slug, pr_number)
    if not entries:
        print("No screenshot changes vs merge-base.")
        if existing is None:
            print("::warning::Could not list PR comments to clear a stale screenshot-diff comment.")
            return 0
        for cid in existing:
            res = _gh_api("-X", "DELETE", f"repos/{repo_slug}/issues/comments/{cid}")
            if res.returncode == 0:
                print(f"Deleted stale screenshot-diff comment {cid}.")
            else:
                print(f"::warning::Could not delete stale screenshot-diff comment {cid}.")
        return 0

    r2 = R2Config.from_env()
    uploader = (lambda key, data: upload_to_r2(r2, key, data)) if r2 is not None else None

    body = format_comment(
        repo_slug=repo_slug,
        pr_number=pr_number,
        head_sha=head_sha,
        entries=entries,
        read_before=lambda p: bytes(_git("show", f"{base_sha}:{p}", repo=repo, binary=True)),
        read_after=lambda p: (repo / p).read_bytes(),
        uploader=uploader,
    )

    if existing is None:
        print("::warning::Could not list PR comments; skipping screenshot-diff comment to avoid duplicates.")
        return 0

    payload = json.dumps({"body": body})
    if existing:
        cid = existing[0]
        res = _gh_api("-X", "PATCH", f"repos/{repo_slug}/issues/comments/{cid}", "--input", "-", input_text=payload)
        if res.returncode == 0:
            print(f"Updated screenshot-diff comment {cid}.")
        else:
            print(f"::warning::Could not update screenshot-diff comment {cid}: {res.stderr.strip()}")
    else:
        res = _gh_api("-X", "POST", f"repos/{repo_slug}/issues/{pr_number}/comments", "--input", "-", input_text=payload)
        if res.returncode == 0:
            print("Posted new screenshot-diff comment.")
        else:
            print(f"::warning::Could not post screenshot-diff comment: {res.stderr.strip()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
