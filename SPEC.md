# Specification

`mikelward/ci-screenshots` provides a reusable GitHub Actions workflow
(`.github/workflows/post-screenshot-diff.yml`) and publisher script
(`post_screenshot_diff.py`) that post an auto-updated pull request comment with inline
visual diffs for added or modified PNG snapshots.

## Why Cloudflare R2

Private GitHub repositories cannot reliably render repo-relative
`github.com/<repo>/raw/<sha>/...` image embeds in pull request comments across GitHub
Mobile and strict-cookie browsers. Hosting short-lived PNG composites in a shared
Cloudflare R2 bucket under unguessable 128-bit content-addressed keys solves that at zero
cost within the R2 free tier.

## Workflow contract (`.github/workflows/post-screenshot-diff.yml`)

### Inputs

| Input | Required | Default | Meaning |
| --- | --- | --- | --- |
| `snapshot-dir` | yes | — | Repo-relative path to committed PNG snapshots (no leading `/` or `..`). |
| `head-sha` | yes | — | 40-character hex commit SHA of the PR head to inspect as data. |
| `base-ref` | yes | — | Pull request base branch name (`github.event.pull_request.base.ref`). |
| `pr-number` | yes | — | Pull request number (`github.event.pull_request.number`, digits only). |
| `r2-account-id` | no | `""` | Cloudflare account ID (falls back to `secrets.r2-account-id`, `SCREENSHOT_DIFF_R2_ACCOUNT_ID`, or `CLOUDFLARE_ACCOUNT_ID`). |
| `r2-bucket` | no | `""` | R2 bucket name (falls back to `vars.SCREENSHOT_DIFF_R2_BUCKET`, then `ci-screenshots`). |
| `r2-public-url` | no | `""` | Public HTTPS base URL for the R2 bucket (falls back to `secrets.SCREENSHOT_DIFF_R2_PUBLIC_URL`, then `vars.SCREENSHOT_DIFF_R2_PUBLIC_URL`). |
| `environment` | no | `ci-screenshots` | GitHub deployment environment the job declares, where the R2 settings are kept as secrets. |

### Secrets

| Secret | Required | Meaning |
| --- | --- | --- |
| `r2-token` | no | Cloudflare API token with R2 object write access (falls back to `secrets.SCREENSHOT_DIFF_R2_TOKEN`). |
| `r2-account-id` | no | Optional secret fallback when the Cloudflare account ID is stored as a secret. |

A caller passing `secrets: inherit` supplies all three R2 settings from the `ci-screenshots`
environment instead: `SCREENSHOT_DIFF_R2_TOKEN`, `SCREENSHOT_DIFF_R2_ACCOUNT_ID` and
`SCREENSHOT_DIFF_R2_PUBLIC_URL`. Only the token is sensitive; the other two are secrets so
that one mechanism (`repo setup` in `mikelward/repo`) places and checks all three. Settings
named by the caller, and repository-level ones, keep working.

### Security boundary

- An environment secret reaches only the job that declares the environment, so the R2 token
  never reaches a caller's other jobs, such as a dependency batch that runs what it resolved.
- Callers must gate invocation on same-repo pull requests
  (`github.event.pull_request.head.repo.full_name == github.repository`) so fork PRs never
  access the R2 upload token or `pull-requests: write`.
- The workflow validates `head-sha` (40 hex chars), `pr-number` (digits), `base-ref`
  (non-empty), and `snapshot-dir` (relative path without `..`) before checking out code.
- The caller's repository is checked out at `inputs.head-sha` (`fetch-depth: 0`,
  `persist-credentials: false`) strictly as data — nothing from the caller tree is
  executed.
- `post_screenshot_diff.py` is checked out separately from `mikelward/ci-screenshots@main`
  into `.ci-screenshots` (`sparse-checkout: post_screenshot_diff.py`).
- Workflow top-level `permissions: {}`; the job requests only `contents: read` and
  `pull-requests: write`.

## Publisher contract (`post_screenshot_diff.py`)

- Compares `git merge-base HEAD origin/<base-ref>` against `HEAD` for added (`A`),
  modified (`M`), and removed (`D`) `.png` files under `SCREENSHOT_DIFF_DIR` (`--no-renames`).
- If no snapshots were added, modified, or removed, deletes any existing PR comment
  starting with `<!-- screenshot-diff -->` and exits 0.
- For each modified snapshot (up to 20 per comment), generates a 3-panel
  **Before | After | Diff** PNG (differing pixels highlighted in `#ff0000`, each panel
  scaled to at most 360 px wide with 8 px `#202020` gaps) and records the exact changed
  pixel count at full resolution.
- Uploads added PNGs (after-image), removed PNGs (before-image from merge-base), and
  modified composites via the Cloudflare REST API
  (`PUT https://api.cloudflare.com/client/v4/accounts/{account_id}/r2/buckets/{bucket}/objects/{key}`)
  using `Authorization: Bearer <token>`, `Cache-Control: public, max-age=604800, immutable`
  (7 days), and `User-Agent: ci-screenshots/1`.
- Object keys are `<repo-name>/pr-<pr-number>/<sha256[:32]>.png` so one shared
  `ci-screenshots` R2 bucket cleanly isolates repositories without collisions.
- If any of the four R2 fields is missing, posts a pixel-diff summary table with direct
  links to GitHub's native `Files changed` image diff and no `<img>` tags.
- If an upload fails or the 90-second total upload budget is exceeded, logs a GitHub
  Actions warning (`::warning::...` without secrets) and degrades the remaining entries to
  native links without failing CI.
- Updates the first existing `<!-- screenshot-diff -->` comment in place via `PATCH`, or
  creates one via `POST`.
