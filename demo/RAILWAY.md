# Railway: one service, one public link

The **root Dockerfile** builds the browser UI, FastAPI API and the complete
BM25 + MedCPT search bundle into one image. You do not need PostgreSQL, a
separate frontend service, or local data files for this deployment. The app
reads its bundled SQLite index; submitted notes are not persisted by the app.

## Why the first GitHub deployment crashed

`demo/Dockerfile` is the lean app image for the old two-service Compose setup.
Compose supplies a separate index image and mounted volume. Railway does not
execute that Compose setup when it deploys the GitHub repository. The app
therefore started without `/data/bm25.sqlite`, and without the hybrid runtime's
vector bundle and model dependencies.

The root Dockerfile instead copies `/payload` from the existing published
`ghcr.io/ss-941996/clinical-trial-hybrid-index` image into `/opt/trial-bundle`.
It checks every manifest checksum during the build and installs the hybrid
requirements. It preserves the chosen lexical + MedCPT + RRF pipeline.

## Set up the existing Railway service

1. Push these changes to your repository's `main` branch.
2. In **clinical-trial-matcher → Settings → Source**, set **Root Directory**
   to `/` (repository root), not `/demo`.
3. Use the root **Dockerfile** as the builder. Clear any old build/start-command
   override. The image starts with `python serve.py`.
4. Under **Variables**, remove stale overrides for `TRIAL_INDEX_PATH`,
   `TRIAL_HYBRID_BUNDLE`, `TRIAL_CONFIG_PATH`, `TRIAL_INDEX_IMAGE` and `TRIAL_PIPELINE` unless you
   deliberately provide a different compatible collection. Defaults are in the
   root Dockerfile. Railway's `PORT` is honoured; `HOST` must be `0.0.0.0`.
5. Set the healthcheck path to `/health/ready`, with a 300-second timeout.
   Redeploy, then use **Networking → Generate Domain**. Use the app's actual
   listening port if the domain form asks for one.
6. Open the domain and test a synthetic example. Open `/config` to check the
   actual collection snapshot, count, `lexical_medcpt_rrf` pipeline and bundle
   checksum. A successful build alone is not a successful search test.

The optional `.railway/railway.ts` declares the same service settings. It is not
required for the dashboard steps. Link the existing project and inspect
`railway config plan` before applying; do not create a second project. Variables
remain dashboard-managed. This uses Railway's current IaC format rather than
adding a deprecated `railway.toml` file.

### Important: access to the existing data image

The exact image digest comes from the repository's recorded passing deployment,
not from a new encoding run. The initial pin is the **19 November 2026 snapshot,
65,160 trials**; it is not a claim of up-to-date recruiting status. The app shows
its snapshot. The weekly workflow below can advance that pin from the newer
checkpoint after verification.

Railway's Docker builder must be able to pull that GHCR data image. Public
repository visibility does **not** make its packages public automatically.
If the build reports `denied` or `unauthorized` for the index image, open your
GitHub profile → Packages → **clinical-trial-hybrid-index → Package settings**
and check its visibility. For this public-registry-data demo, make it public
only if that package is intended for public distribution. A private package
requires a build environment with authorised registry credentials; do not add a
GitHub token to Dockerfile `ARG`, `ENV`, or committed files. Actions can pull a
private package when this repository has read access to it.

A deleted package/digest cannot be recovered from the source code alone. If
necessary, recover it from your existing Docker image/volume and republish the
same verified bundle. No automatic fallback swaps in a different search method.

### Memory and costs

The full bundle and query model are larger than a simple API. Start by allowing
at least 1 GiB RAM, then measure actual peak usage; this is not a guarantee that
1 GiB is sufficient. The smallest free instance may run out of memory.
No external model API is used for search. Railway CPU, memory, image and network
limits still apply; choose spending limits deliberately. No Railway resource or
paid plan is created by these repository changes.

No volume is needed for this read-only dataset: it is part of the immutable
image and remains available through redeploys. The app's local writable files
are still ephemeral. Configure optional `DEMO_USERNAME`, `DEMO_PASSWORD`, and
`REQUIRE_AUTH=true` if you want password-protected demo access.

## Keep the existing weekly GitHub refresh

The **Refresh recruiting trial index** workflow remains scheduled for Monday
17:00 Europe/Berlin. It still restores the GHCR checkpoint, downloads registry
changes, reuses/updates vectors, verifies search and builds a data image.
The Azure login and Container Apps deployment steps have been removed.

For Railway releases it now:

1. Publishes the verified data image and obtains its immutable digest.
2. Updates only the root Dockerfile's data-image pin and
   `demo/railway-release.json`.
3. Builds the combined candidate image and runs real hybrid search smoke tests.
4. Commits those two files to `main`; Railway's GitHub auto-deploy picks it up.
5. Waits for the public API to serve the **exact bundle checksum**, snapshot,
   trial count and hybrid pipeline, and checks two synthetic searches.
6. Advances `clinical-trial-refresh-state:active` only after hosted checks pass.

If hosted verification fails after the pin commit, the workflow reverts its own
pin commit and verifies the previous release, provided nobody else has changed
`main`. It never force-pushes over other work. A branch-protection rejection or
independent edit requires owner review; the checkpoint stays unchanged.

### One-time workflow configuration

- Keep `clinical-trial-refresh-state:active` in GHCR. It contains the saved
  vector cache and model artifacts needed for incremental refresh; code alone
  cannot replace it. Grant this repository Actions read/write access to the
  checkpoint and data packages.
- Set repository **Settings → Secrets and variables → Actions → Variables →
  `RAILWAY_APP_URL`** to the generated `https://...up.railway.app` URL.
- Allow the workflow's `GITHUB_TOKEN` to write repository contents (and ensure
  branch rules allow its pin commits). These are normal fast-forward pushes.
- Enable Railway auto-deploy from `main`. Disable Railway's **Wait for CI** for
  refresh-bot commits: GitHub does not trigger another Actions run for a push
  made with `GITHUB_TOKEN`; the refresh already tests the candidate before push.
- If the hosted app is password protected, add matching Actions secrets
  `DEMO_USERNAME` and `DEMO_PASSWORD` for hosted checks.

Manual runs leave **deploy** unchecked by default. They rehearse the refresh
without committing or updating Railway. Select it to deploy the restored active
checkpoint even if the registry has not changed. The workflow fails early when
a release is requested without `RAILWAY_APP_URL`.

The separate **Railway checks** workflow tests code and builds the combined
image, including a non-default `PORT` and real searches. It does not deploy to
Azure or publish patient notes. Inspect its result before sharing the URL.

## Local smoke test and data recovery

From the repository root, with Docker running:

```powershell
docker build -t clinical-trial-matcher:railway .
docker run --rm -p 8000:8000 clinical-trial-matcher:railway
# In another terminal:
python demo/railway_release.py smoke --url http://localhost:8000 --timeout 300
```

To restore the published bundle locally, no model re-encoding is needed:

```powershell
$image = (Get-Content demo/railway-release.json -Raw | ConvertFrom-Json).index_image
docker pull $image
$container = docker create $image
try {
    New-Item -ItemType Directory -Force data/indexes/railway-restored | Out-Null
    docker cp "${container}:/payload/." data/indexes/railway-restored/
} finally {
    docker rm $container
}
```

For the old local Compose workflows, retain their versioned data volumes.
Azure-specific scripts/templates/tests are archived under `archive/azure`.
This migration does not stop or delete existing Azure resources.
