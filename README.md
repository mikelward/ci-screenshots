# ci-screenshots

Reusable GitHub Actions workflow for posting inline **Before | After | Diff** pull request
screenshot comments backed by a shared Cloudflare R2 bucket.

## Consumer setup

Add a `post-screenshot-diff` job to your repository's `.github/workflows/ci.yml` (gated to
same-repo pull requests so forks never reach the R2 token or `pull-requests: write`):

```yaml
  post-screenshot-diff:
    name: post-screenshot-diff
    needs: [classify]
    if: github.event_name == 'pull_request_target' && github.event.pull_request.head.repo.full_name == github.repository && needs.classify.outputs.docs_only != 'true'
    uses: mikelward/ci-screenshots/.github/workflows/post-screenshot-diff.yml@main
    permissions:
      contents: read
      pull-requests: write
    with:
      snapshot-dir: apps/android/app/snapshots/
      head-sha: ${{ github.event.pull_request.head.sha }}
      base-ref: ${{ github.event.pull_request.base.ref }}
      pr-number: ${{ github.event.pull_request.number }}
    # The R2 settings live in the `ci-screenshots` environment, which only the
    # called workflow's own job declares; `inherit` is how they reach it.
    secrets: inherit # zizmor: ignore[secrets-inherit]
```

If your workflow already runs `mikelward/ci-commit-artifact` (`sync-screenshots`), use
`needs: [sync-screenshots]`, `if: needs.sync-screenshots.result == 'success'`, and
`head-sha: ${{ needs.sync-screenshots.outputs.commit-sha }}`.

If your repository runs zizmor with an `unpinned-uses` policy, allowlist the reusable
workflow in `.github/zizmor.yml`:

```yaml
"mikelward/ci-screenshots/.github/workflows/post-screenshot-diff.yml": ref-pin
```

Keep `post-screenshot-diff` outside your required merge gate (`lanes`) so a transient R2
outage never blocks merges.

## One-time Cloudflare R2 setup

Enable R2 in the Cloudflare dashboard, then create one shared bucket (`ci-screenshots`)
with 7-day automatic object expiry and a public URL:

```sh
npx wrangler@4 login
npx wrangler@4 r2 bucket create ci-screenshots
npx wrangler@4 r2 bucket lifecycle add ci-screenshots --name expire-7d --expire-days 7
npx wrangler@4 r2 bucket dev-url enable ci-screenshots
```

Create a Cloudflare **API Token** (not an S3 access key pair — uploads use the Cloudflare
REST API with `Authorization: Bearer …`):

- Account API Token (**Manage Account → Account API Tokens → Create Token**): scope
  **R2 Buckets → `ci-screenshots`**, permission **Workers R2 Storage Bucket Item → Edit**
  (or a User API Token at https://dash.cloudflare.com/profile/api-tokens with
  **Account → Workers R2 Storage → Edit**).

Then store the three settings as secrets in each consumer repository's `ci-screenshots`
environment. `repo setup` (`mikelward/repo`) does this for every repository that calls this
workflow. By hand:

```sh
gh api --method PUT repos/OWNER/REPO/environments/ci-screenshots
gh secret set SCREENSHOT_DIFF_R2_TOKEN -R OWNER/REPO --env ci-screenshots
gh secret set SCREENSHOT_DIFF_R2_ACCOUNT_ID -R OWNER/REPO --env ci-screenshots
gh secret set SCREENSHOT_DIFF_R2_PUBLIC_URL -R OWNER/REPO --env ci-screenshots
```

Keep the environment free of protection rules, or every comment waits for approval.

A repository that names its settings in `with:` and `secrets:`, from repository-level
variables and secrets, keeps working.

The `SCREENSHOT_DIFF_R2_BUCKET` variable defaults to `ci-screenshots` and only needs to be
set if you use a different bucket name.

## Impact

- **Privacy**: Only committed synthetic test screenshots are uploaded, under unguessable
  128-bit content-addressed keys (`<repo>/pr-<n>/<sha256[:32]>.png`) with 7-day expiry.
- **Reliability**: Runs with `continue-on-error: true`, bounds uploads to 90 seconds, and
  degrades cleanly to a pixel-diff table with native GitHub `Files changed` links when R2
  is unconfigured or unreachable.
- **Cost**: \$0/month within Cloudflare R2's free tier (10 GB storage, 10M Class B reads,
  1M Class A writes per month).

## Testing

```sh
python3 -m unittest discover -p '*_test.py' -v
pipx run --spec zizmor==1.30.0 zizmor --no-progress --offline .
```
