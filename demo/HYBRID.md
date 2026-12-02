# Selected hybrid pipeline (19 November 2026)

```mermaid
flowchart TD
    P[Patient note] --> L[Balanced lexical search: top 1,000]
    P --> M[MedCPT vector search: top 1,000]
    L --> F[Weighted RRF: equal weights, constant 60]
    M --> F
    F --> C[Keep top 200 unique trials]
    C --> T[Display top 10 directly]
```

No cross-encoder runs in this pipeline. Query inference uses the locally cached
quantized MedCPT query encoder with one ONNX thread. Trial vectors are reused;
serving never encodes trials or downloads a model. One search executes at a time.

The working bundle contains **5,120 historical trials**, not the current 65,080
recruiting records. It uses exactly the vectors evaluated in the pilot; it favours
earlier trial IDs and is not representative. The frontend reports the loaded
collection and this limitation. Eligibility remains unchecked.

## Run locally

From the repository root in PowerShell, with Python 3.12:

```powershell
py -3.12 -m venv .venv-hybrid
& .\.venv-hybrid\Scripts\python.exe -m pip install -r .\demo\requirements-hybrid.txt
& .\.venv-hybrid\Scripts\python.exe .\demo\build_hybrid_bundle.py --spec .\demo\bundles\pilot.json
& .\.venv-hybrid\Scripts\python.exe .\demo\serve_hybrid.py
```

Open <http://127.0.0.1:8000>. The bundle is already built on the development
machine; skip the build command to use it. The build command creates a new
versioned bundle and refuses to overwrite an existing output directory.
Packaging requires the original cached vectors, pilot report, SQLite subset and
pinned query model. These large local assets are not committed to Git.

`serve_hybrid.py` uses one logical CPU, low priority and one numeric thread. No
reranking and no automatic pausing. Override `PORT` if 8000 is occupied. Submitted
notes are not saved or written to the access log.

## Configure another collection

The builder accepts `--spec <JSON file>` and an optional `--output <new directory>`.
The checked-in `demo/bundles/pilot.json` is the historical pilot preset. Copy it
for a future collection and configure:

| Setting | Meaning |
|---|---|
| `source_index` / `source_index_sha256` | Prepared lexical SQLite index and its expected checksum |
| `vector_cache` | Completed vector cache with `complete.json` and verified `.npz` shards |
| `protocol` | Encoding protocol matching the cache, pinned models and token settings |
| `query_model_dir` | Compatible local ONNX query encoder, tokenizer, card and licence |
| `output_dir` | New versioned serving bundle directory |
| `collection` | Snapshot date, source, dataset kind and optional collection notice |

All spec paths are relative to the spec file; `--output` is relative to the
working directory. There is no fixed record count in the builder: it derives
count and vector dimensions, checks all lexical/vector identities, preserves
index tables and metadata, and publishes only a fully copied bundle. Query
length and model provenance follow the verified encoding protocol. The runtime
supports the MedCPT/BERT CLS ONNX format and dot-product search; arbitrary model
architectures are not interchangeable.

Choose a bundle at runtime without changing source code:

```powershell
$env:TRIAL_HYBRID_BUNDLE = (Resolve-Path .\data\indexes\medcpt-pilot-portable-v1).Path
& .\.venv-hybrid\Scripts\python.exe .\demo\serve_hybrid.py
```

Alternatively set `TRIAL_CONFIG_PATH` to a JSON file containing, for example:

```json
{
  "hybrid_bundle": "../data/indexes/my-versioned-collection",
  "semantic_rrf_weight": 1.0,
  "fusion_balance_weight": 2.0
}
```

Paths inside this file resolve relative to the configuration file. Unspecified
settings retain defaults; environment variables take precedence. An optional
`trial_index` or `TRIAL_INDEX_PATH` can select an index explicitly, but its
checksum and identities must match the bundle. Server weights are configurable;
the selected default remains equal-weight lexical/semantic RRF. The frontend
keeps one search action and reads collection size, snapshot and notice from
`/config`; it does not assume a fixed trial count.

## Step 1 verification

The generalised builder was checked with synthetic two- and seven-trial
collections and the real cached pilot. Five sequential API searches through the
new pilot bundle must reproduce the saved hybrid top ten exactly; see
[verification](../reports/hybrid-configurable-v1/README.md).

```powershell
& .\.venv-hybrid\Scripts\python.exe .\demo\run_tests.py
$env:TRIAL_HYBRID_BUNDLE = (Resolve-Path .\data\indexes\medcpt-pilot-portable-v1).Path
& .\.venv-hybrid\Scripts\python.exe .\demo\verify_hybrid.py --report .\reports\hybrid-configurable-v1\verification.json
```

New collection preparation and trial encoding are separate steps and were not
started during Step 1. No Azure resources are used by these commands.

## Results and rollout

On five reused 2021 development notes: hybrid nDCG@10 **0.3030**, eligible
recall@10 **27.78%**, recall@200 **88.89%**. Recall covers only three patients
with eight judged eligible trials in this subset. Weight selection reused these
patients. This is a screening result, not a full-corpus quality claim.

## Package the completed hybrid bundle in Docker

After the current MedCPT run reports `stage: complete`, run these commands from
the repository root with Docker Compose 2.17 or newer and BuildKit enabled:

```powershell
$env:HYBRID_BUNDLE_PATH = (Resolve-Path '.\data\current\ctgov-download-20261119-medcpt\serving-bundle' -ErrorAction Stop).Path
$env:HYBRID_INDEX_VERSION = 'ctgov-20261119-medcpt-v1'
docker compose -f demo/compose.hybrid.yaml up --build -d
```

Open <http://127.0.0.1:8000>. The index image verifies and copies the published
SQLite index, vector shards, query encoder and manifest into the versioned
volume. The app mounts that volume read only and encodes incoming notes on CPU.
The image build uses only the finished serving bundle as its data input;
encoding checkpoints and the raw download stay outside the build context.

To rebuild only the app with the same index already in place:

```powershell
docker compose -f demo/compose.hybrid.yaml up --build -d --no-deps matcher
```

Use a new `HYBRID_INDEX_VERSION` for each refreshed bundle so it gets a separate
image tag and volume. For Azure Container Apps, the same index image can run as
an init container and seed a shared replica volume mounted at `/data`. The app
then uses the same bundle paths as in Compose. The volume is reseeded for new
replicas. Measure the full bundle's startup time and peak app memory before
choosing Azure resources; the local 1 GiB Compose limit is a starting point.

## Refresh locally with the previous embedding cache

Use a new recruiting JSON snapshot and its download date. Set
`$newJson` to its path and `$newDate` to its date in `YYYY-MM-DD` format.
The previous run must have a completed vector export.

```powershell
$previous = '.\data\current\ctgov-download-20261119-medcpt'
.\scripts\run_current_medcpt.ps1 -Action Run -Source $newJson -SnapshotDate $newDate -PreviousRun $previous
```

The worker opens the prior `vectors.sqlite` read only and retains the
snapshot-specific protocol for resuming the new run. It imports a vector
when the NCT ID, input hash, encoder fingerprint, and vector checksum agree.
The fresh SQLite index and vector shards contain only current recruiting IDs.
The run directory holds the new checkpoint, `serving-bundle/`, and
`refresh-report.json`. Rerun the same command to resume an interrupted build.

The report counts reused, new, changed, invalid, and removed entries.
For changed text, the report compares the old vector with the newly encoded
vector at a cosine threshold of **0.95**. The new bundle serves the newly
encoded vector for every changed trial.

## V2 local refresh rehearsal

From the repository root, rehearse a refresh with a local recruiting JSON array,
its download date, and a previous completed MedCPT run. Pick a separate output
directory. Reuse that directory to resume the same input and encoder settings.

```powershell
& .\.venv-hybrid\Scripts\python.exe -m src.local_refresh rehearse --source $newJson --snapshot-date $newDate --previous-run $previous --run-dir $newRun
```

The rehearsal writes snapshot-diff.json (NCT IDs by category), refresh-report.json
(vector reuse and encoding counts), and local-verification.json (outcome, stage
and search result). It loads the new serving bundle in the app and runs a search
through the local API. No publication or deployment is part of this command.

The separate fetch command reads /api/v2/version and requests all RECRUITING
records using the importer's field list and pages of up to 1,000 studies. Run
it only when a registry download is desired. Pass --accepted-timestamp with
the exact dataTimestamp from the last verified release to skip a repeat.

```powershell
& .\.venv-hybrid\Scripts\python.exe -m src.local_refresh fetch
```

Download output includes recruiting.json and its companion snapshot.json with
the registry timestamp, download date, unique-trial count and source checksum.
Keep both files together for the rehearsal. Older manually exported JSON arrays
can be rehearsed using their known download date without a registry timestamp.

### Weekly local database refresh

The Monday 17:00 Europe/Berlin automation runs the same command used for
a manual refresh from the repository root:

    .\.venv-hybrid\Scripts\python.exe -u -m src.weekly_refresh

It compares the registry release timestamp with the active local version.
For a new release it downloads or resumes the recruiting snapshot, compares
it with the previous verified run, builds and tests the search bundle, then
builds the local Docker index image. An interrupted release retains its
checkpoint. A failed stage leaves the previous accepted version available.

Each verified serving SQLite database is retained byte-for-byte at
data/current/by-sha256/<sha256>.sqlite. The matching record under
reports/database-versions/<sha256>.json contains its source and bundle hashes,
registry timestamp when available, record count, and previous database hash.
Large data files remain in local storage. The active local version and Docker
image ID are recorded in data/current/active-local-database.json. Inspect
data/current/weekly-refresh-result.json for the latest outcome. Hosted releases
use the separate release procedure below.

### Synchronize a verified refresh with Docker

After a passing local rehearsal, package the exact verified bundle locally.

    ./scripts/sync_hybrid_release.ps1 -RunDirectory $newRun

The local Docker tag includes the snapshot date and the SHA-256 of manifest.json.
The manifest covers SQLite, vector shards and the query model. The build verifies
the payload and the script reads the manifest checksum back from the built image.
Local-image.json records the source checksum, bundle checksum, local image ID
and tag. Sync-result.json records the outcome of the last attempt.

When hosted rollout is desired, the same command accepts -Release and
-PreviousRelease pointing to the last passing Azure verification JSON.
That mode publishes the verified index image, records its registry digest in
published-index.json, and targets the existing app image with the new index.
It checks both deployed digests and performs the hosted search and trial-detail
checks before writing verified-release.json. A failed rollout attempts to
restore the previous pair and saves rollback-verification.json after a passing
recovery check. Use the resulting passing hosted report as the next baseline.
A data refresh uses the existing app image. Changes to application code follow
the app-image build and deployment procedure below.

A successful hosted index deployment or rollback merges the
`verified-hybrid-index` tag onto the Container App. The tag holds the pinned
index digest, snapshot date and trial count together. The identity running
the index release needs permission to update Azure resource tags. An app-only
push reads this record before updating the matcher and uses it to check the
hosted collection after rollout. Missing or mismatched metadata for a refreshed
index stops the update. The original November deployment can bootstrap from
its checked-in passing report when its hostname and exact index digest match.

## Publish the tested hybrid images to GHCR

After testing both images locally, sign in to GHCR with a GitHub token that
can write packages. Enter the token at Docker's password prompt. Use the same
index version that you built locally and pick a new app version for each release.

```powershell
$owner = 'ss-941996'
docker login ghcr.io --username $owner
.\scripts\publish_hybrid_images.ps1 -Owner $owner -AppVersion 'hybrid-v1' -IndexVersion $env:HYBRID_INDEX_VERSION
```

The script pushes the two existing local `linux/amd64` images. Record the
`sha256` image digests shown by `docker push` for deployment. For a later app
release that reuses the same published index image, run:

```powershell
.\scripts\publish_hybrid_images.ps1 -Owner $owner -AppVersion 'hybrid-v2' -AppOnly
```

The packages can stay private with GHCR pull credentials configured in Azure.
The existing Azure template is for the keyword-only demo and still needs to be
adapted for these hybrid images.

### Weekly incremental updates

The local weekly runner compares the new recruiting snapshot with the last accepted snapshot by NCT ID before building a candidate. It copies the previous SQLite catalog and keyword index, removes departed trials, inserts entrants, and updates affected search text, condition frequencies and served metadata. For vectors, it copies verified exact matches and encodes entrants and computes candidate vectors for trials with changed search inputs. Edited trials retain their previous vector when candidate cosine similarity is at least 0.95. Local QA checks each ID's encoding decision against the snapshot diff and checks reused vector bytes against the previous cache. A mismatch stops the release before the active database pointer advances. Snapshot download, integrity checks, bundle export and local image packaging still cover the complete version.
