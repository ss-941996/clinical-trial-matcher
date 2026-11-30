# Low-cost Azure recruiter demo

The hybrid demo uses **Azure Container Apps Consumption** and two images. The app runs the MedCPT query encoder and hybrid retrieval. The index image supplies the prebuilt SQLite index, trial vectors, and query model.

## Deploy app changes from GitHub Actions

Each push to `main` runs **Deploy hybrid demo**. It builds the Linux/amd64 hybrid app, publishes a commit-tagged image to the app package in GHCR, and updates the existing `trial-matcher-hybrid` app by digest. The current index digest, GHCR pull credentials, public URL, and 0–1 replica settings stay in place. GitHub Actions then checks readiness, the configured snapshot and trial count, a synthetic hybrid search, and trial details. A passing run uploads `azure-hybrid-smoke-report` with the URL, revision, and both digests. If a check fails after Azure has switched traffic, use the previous passing report to restore the previous app digest.

Set this up once before pushing the workflow to `main`.

1. Open the **`clinical-trial-matcher` GHCR package → Package settings → Manage Actions access**. Add the `ss-941996/clinical-trial-matcher` repository with **Write** access. The workflow publishes with its built-in GitHub token. [GitHub package access](https://docs.github.com/en/packages/learn-github-packages/configuring-a-packages-access-control-and-visibility)
2. In Microsoft Entra, create an app registration for GitHub deployment. Under **Certificates & secrets → Federated credentials**, add **GitHub Actions deploying Azure resources** for owner `ss-941996`, repository `clinical-trial-matcher`, and entity type **Branch** with name `main`. In the Azure Portal, open the **`trial-matcher-hybrid` Container App → Access control (IAM)** and assign that app registration's service principal **Container Apps Contributor** at the Container App scope. [Azure OIDC setup](https://learn.microsoft.com/en-us/azure/developer/github/connect-from-azure-openid-connect) · [Container Apps roles](https://learn.microsoft.com/en-us/azure/role-based-access-control/built-in-roles/containers#container-apps-contributor)
3. In the GitHub repository, go to **Settings → Secrets and variables → Actions → New repository secret**. Add `AZURE_CLIENT_ID` (the app registration's Application ID), `AZURE_TENANT_ID` (its Directory ID), and `AZURE_SUBSCRIPTION_ID` (the subscription that hosts the Container App).
4. Push the workflow to `main` and open **Actions → Deploy hybrid demo**. You can also rerun the workflow manually on `main`. Azure uses the GHCR pull credential already configured on the Container App, so keep it current for both private packages.

The first deployment, infrastructure changes, and index refreshes use the Bicep deployment below. The smoke test defaults to the November 19 snapshot of 65,160 trials. When rolling out a new index, supply `-ExpectedSnapshot` and `-ExpectedTrialCount` to the script and update those expected values for future app releases.

## Deploy the hybrid release

The `hybrid-v2` app and `ctgov-20261119-medcpt-v1` index are already published. Keep both packages private and create a separate classic GitHub token with `read:packages` for Azure. Run the commands from the repository root in PowerShell 7 and paste that token at the script's hidden prompt. [Create a read-only GHCR token](https://github.com/settings/tokens/new?scopes=read:packages)

```powershell
az login
az account set --subscription 'Azure subscription 1'
.\scripts\deploy_hybrid_demo.ps1
```

If you already signed in with `docker login ghcr.io` using that read-only
token, run `.\scripts\deploy_hybrid_demo.ps1 -UseDockerLogin` to use the
credential from Docker's credential helper. The script checks both pinned
manifests with Docker Buildx before sending the credential to Azure.

The script checks pull access to both digests before creating resources and sends the token to Azure as a secure Bicep parameter for the Container Apps registry secret. It deploys in Germany West Central with zero to one replica. After readiness it verifies the snapshot, trial count, hybrid results, trial detail fields, and rejection of keyword-only overrides. On success it writes the live URL, ready revision, both image digests, and smoke-test results to `reports/current-medcpt-download-v1/azure-<revision>.json`. To restore that release, rerun the same command with the report's `app_image` and `index_image` as `-AppImage` and `-IndexImage`. Use `-PublicImages` for releases where both images are already public.

Open the URL from the report. Select the diabetes example, run the search, and expand **Why did this match?** and **Read source eligibility criteria** on the first card.

## Cost choices

- App allocation: 0.5 vCPU / 1 GiB, one worker; minimum 0 and maximum 1 replica. The small init container copies and checks the index before app startup.
- GHCR hosts both images. The Azure deployment creates no Azure Container Registry.
- The init container uses replica-local `EmptyDir` storage. No Azure Files, managed database, GPU, private network, custom domain, or Log Analytics workspace is provisioned.
- Scale-to-zero loses this ephemeral index copy. Each new replica may pull images and recopy/check the index. Expect a cold start; keeping one replica warm costs more. Local Docker instead retains its named volume.
- One active search and a global 10/minute process limit reduce load. They do not prevent all unwanted traffic or enforce a spending cap. Optional Basic authentication is available for a private demo.

Container Apps' monthly subscription-level grants currently cover 180,000 vCPU-seconds, 360,000 GiB-seconds and 2 million requests. Usage above these grants, other resources, and data transfer can cost money. A quiet demo may fit the grants, but there is no guaranteed zero-cost estimate. Configure a small resource-group budget alert (for example EUR 5), check Cost Analysis after launch, and review after a week. A budget sends alerts; it does **not** automatically stop spending. See [official billing](https://learn.microsoft.com/en-us/azure/container-apps/billing), [storage limits](https://learn.microsoft.com/en-us/azure/container-apps/storage-mounts), and [log destinations](https://learn.microsoft.com/en-us/azure/container-apps/log-options).

## Publish the keyword-only images when ready

The commands below use the keyword-only demo configuration.

From the project root after local Docker verification. Replace `YOUR_GITHUB_USERNAME` with the account that owns your packages; publishing changes a remote service and is a manual next step.

```powershell
$owner = 'YOUR_GITHUB_USERNAME'
$m = Get-Content .\data\manifests\ctgov-current.json -Raw | ConvertFrom-Json
$tag = "$($m.dataset_id)-$($m.sha256.Substring(0,12))"
docker login ghcr.io -u $owner
docker tag clinical-trial-matcher:local "ghcr.io/$owner/clinical-trial-matcher:recruiter-v1"
docker tag "clinical-trial-index:$tag" "ghcr.io/$owner/clinical-trial-index:$tag"
docker push "ghcr.io/$owner/clinical-trial-matcher:recruiter-v1"
docker push "ghcr.io/$owner/clinical-trial-index:$tag"
```

Make both GHCR packages public. Record the registry's pushed `sha256` image digests; the index file checksum in the manifest is a different value from the image digest. The template accepts digest-pinned references such as `ghcr.io/account/clinical-trial-matcher@sha256:...`. Test unauthenticated image pulls before deploying. Azure Container Apps needs `linux/amd64` images; ARM machines must build for that platform.

## Review, then deploy

The template `azure/main.bicep` creates only a Container Apps environment and app, with HTTPS, health probes, zero-to-one scaling, and replica-local index storage. It uses publicly accessible images and creates no image registry. `reviewOn` is a reminder tag, not scheduled deletion. Pick a supported region with Consumption quota.

```powershell
az login
$group = 'rg-clinical-trial-demo'
az group create --name $group --location westeurope
$appImage = 'ghcr.io/YOUR_GITHUB_USERNAME/clinical-trial-matcher@sha256:APP_IMAGE_DIGEST'
$indexImage = 'ghcr.io/YOUR_GITHUB_USERNAME/clinical-trial-index@sha256:INDEX_IMAGE_DIGEST'
$m = Get-Content .\data\manifests\ctgov-current.json -Raw | ConvertFrom-Json
$review = (Get-Date).AddDays(30).ToString('yyyy-MM-dd')
az deployment group what-if --resource-group $group --template-file .\demo\azure\main.bicep --parameters appImage=$appImage indexImage=$indexImage indexSha256=$($m.sha256) reviewOn=$review
az deployment group create --resource-group $group --template-file .\demo\azure\main.bicep --parameters appImage=$appImage indexImage=$indexImage indexSha256=$($m.sha256) reviewOn=$review
```

For a private demo, supply `demoUsername` and `demoPassword` through a secure parameters file or approved secret injection, rather than typing the password into shell history. Leave both empty for a public recruiter demo. Authentication settings must be paired or the app refuses startup.

Create the budget alert in Azure Cost Management for this resource group. The commands above do not create one. Before sharing the URL, check readiness, all four examples, reported recruiting status/date, mobile layout, response time, scale-to-zero/cold start, and actual costs. Container images are still downloaded when replicas move or start; separate data layers avoid rebuilding the index on an app update, not all future network transfer.

For an app-only release, publish a new app digest and redeploy using that digest with the **same** index image/checksum. A new replica still needs its ephemeral index copy. For a data refresh, rebuild locally, publish a new versioned data image and deploy its new digest/checksum. Never relabel historical benchmark metrics as current-corpus results.

## Finish the demo

Delete the dedicated resource group after verifying its contents contain only this demo:

```powershell
az resource list --resource-group rg-clinical-trial-demo --output table
az group delete --name rg-clinical-trial-demo
```

The hosted URL then stops working. The same app/index images can still run locally with Docker. Retain screenshots, a short demo video and exact image versions for the portfolio.
