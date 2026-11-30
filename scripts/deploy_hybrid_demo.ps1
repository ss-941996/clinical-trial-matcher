#requires -Version 7.0
[CmdletBinding()]
param(
    [ValidatePattern('^ghcr\.io/ss-941996/clinical-trial-matcher@sha256:[a-f0-9]{64}$')]
    [string]$AppImage = 'ghcr.io/ss-941996/clinical-trial-matcher@sha256:26ec3739417dbb865237fa78e15a3a03b5cba7e326a3391c6abb24f6de0fc666',

    [ValidatePattern('^ghcr\.io/ss-941996/clinical-trial-hybrid-index@sha256:[a-f0-9]{64}$')]
    [string]$IndexImage = 'ghcr.io/ss-941996/clinical-trial-hybrid-index@sha256:0ee5723791b506cce92ca434790565189d3f2cbce8e70d78f9459c328301e60b',

    [string]$ResourceGroup = 'rg-trial-matcher-demo',
    [string]$Location = 'germanywestcentral',
    [string]$AppName = 'trial-matcher-hybrid',
    [string]$GhcrUsername = 'ss-941996',
    [switch]$PublicImages
)

$ErrorActionPreference = 'Stop'

function Invoke-Azure {
    & az @args --only-show-errors
    if ($LASTEXITCODE -ne 0) {
        throw "Azure CLI failed with exit code $LASTEXITCODE."
    }
}

$account = Invoke-Azure account show -o json | ConvertFrom-Json
$registryAuth = @{}
if (!$PublicImages) {
    $password = Read-Host "Paste the read-only GHCR classic token for $GhcrUsername" -AsSecureString
    if (!$password.Length) { throw 'A read-only GHCR token is required for private images.' }
    $registryAuth = @{ Authentication = 'Basic'; Credential = [pscredential]::new($GhcrUsername, $password) }
}

foreach ($image in @($AppImage, $IndexImage)) {
    $repo, $digest = $image.Substring('ghcr.io/'.Length).Split('@')
    $scope = "repository:${repo}:pull"
    $check = 'token exchange'
    try {
        $token = (Invoke-RestMethod "https://ghcr.io/token?service=ghcr.io&scope=$scope" @registryAuth).token
        $check = 'image manifest lookup'
        $manifest = Invoke-WebRequest -Uri "https://ghcr.io/v2/$repo/manifests/$digest" -Headers @{
            Authorization = "Bearer $token"
            Accept = 'application/vnd.oci.image.manifest.v1+json, application/vnd.docker.distribution.manifest.v2+json'
        }
    } catch {
        $status = if ($_.Exception.Response) { [int]$_.Exception.Response.StatusCode } else { 'no response' }
        throw "GHCR $check failed for $image (HTTP $status). Verify that the classic token is active, has read:packages, and belongs to an account with read access to this package."
    } finally {
        $token = $null
    }
    if (@($manifest.Headers['Docker-Content-Digest'])[0] -ne $digest) {
        throw "GHCR did not return the expected image digest for $repo."
    }
    Write-Host "Verified GHCR pull access for $repo."
}

Write-Host "Deploying to $($account.name) in $Location."
$parameters = Join-Path $PSScriptRoot '../demo/azure/hybrid.bicepparam'
Invoke-Azure group create --name $ResourceGroup --location $Location -o none
$deployEnvironment = @{
    TRIAL_DEPLOY_APP_IMAGE = $AppImage
    TRIAL_DEPLOY_INDEX_IMAGE = $IndexImage
    TRIAL_DEPLOY_LOCATION = $Location
    TRIAL_DEPLOY_APP_NAME = $AppName
    TRIAL_DEPLOY_REVIEW_ON = (Get-Date).AddDays(14).ToString('yyyy-MM-dd')
    TRIAL_DEPLOY_GHCR_USER = $null
    TRIAL_DEPLOY_GHCR_TOKEN = $null
}
$previousEnvironment = @{}
try {
    if (!$PublicImages) {
        $deployEnvironment.TRIAL_DEPLOY_GHCR_USER = $GhcrUsername
        $deployEnvironment.TRIAL_DEPLOY_GHCR_TOKEN = $registryAuth.Credential.GetNetworkCredential().Password
    }
    foreach ($key in $deployEnvironment.Keys) {
        $previousEnvironment[$key] = [Environment]::GetEnvironmentVariable($key)
        [Environment]::SetEnvironmentVariable($key, $deployEnvironment[$key])
    }
    $url = Invoke-Azure deployment group create --resource-group $ResourceGroup --name hybrid-demo `
        --parameters $parameters --query properties.outputs.url.value -o tsv
} finally {
    foreach ($key in $previousEnvironment.Keys) {
        [Environment]::SetEnvironmentVariable($key, $previousEnvironment[$key])
    }
    $deployEnvironment.TRIAL_DEPLOY_GHCR_TOKEN = $null
    $registryAuth.Clear()
    if ($password) { $password.Dispose() }
}
Write-Host "Waiting for $url to become ready."

$startup = [Diagnostics.Stopwatch]::StartNew()
do {
    try {
        $ready = (Invoke-RestMethod "$url/health/ready" -TimeoutSec 15).status -eq 'ready'
    } catch {
        $ready = $false
    }
    if (!$ready) { Start-Sleep -Seconds 5 }
} until ($ready -or $startup.Elapsed.TotalMinutes -ge 10)
if (!$ready) { throw "Timed out waiting for $url/health/ready." }
$readinessWaitSeconds = [math]::Round($startup.Elapsed.TotalSeconds, 2)

$config = Invoke-RestMethod "$url/config"
if ($config.pipeline -ne 'lexical_medcpt_rrf' -or !$config.hybrid_only -or $config.reranking_available -or
    $config.snapshot -ne '2026-11-19' -or $config.indexed_trials -ne 65160) {
    throw 'The deployed pipeline or collection differs from the hybrid demo release.'
}

$body = @{
    note = 'A 54-year-old adult has type 2 diabetes treated with metformin, with a recent HbA1c of 8.1%. Kidney function and prior trial participation are unknown.'
    top_k = 10
}
$search = [Diagnostics.Stopwatch]::StartNew()
$match = Invoke-RestMethod "$url/match" -Method Post -ContentType 'application/json' -Body ($body | ConvertTo-Json) -TimeoutSec 90
$search.Stop()
$trial = $match.results[0]
if ($match.pipeline -ne 'lexical_medcpt_rrf' -or $match.rerank_scored_pairs -ne 0 -or $match.candidate_count -ne 200 -or
    @($match.results.trial_id | Sort-Object -Unique).Count -ne 10 -or !$trial.title -or !$trial.eligibility_text -or
    $trial.eligibility_status -ne 'not_assessed' -or !$trial.match_explanation -or
    $trial.registry_url -ne "https://clinicaltrials.gov/study/$($trial.trial_id)") {
    throw 'The hybrid search or trial detail smoke check failed.'
}

$warmSearchSeconds = foreach ($sample in 1..3) {
    $warm = [Diagnostics.Stopwatch]::StartNew()
    $repeat = Invoke-RestMethod "$url/match" -Method Post -ContentType 'application/json' -Body ($body | ConvertTo-Json) -TimeoutSec 90
    $warm.Stop()
    if ($repeat.pipeline -ne $match.pipeline -or ($repeat.results.trial_id -join ',') -ne ($match.results.trial_id -join ',')) {
        throw "Warm search $sample returned a different ranking."
    }
    [math]::Round($warm.Elapsed.TotalSeconds, 3)
}

foreach ($method in @('bm25','fusion')) {
    $body.method = $method
    $rejected = Invoke-WebRequest "$url/match" -Method Post -ContentType 'application/json' -Body ($body | ConvertTo-Json) -SkipHttpErrorCheck
    if ($rejected.StatusCode -ne 422) { throw "Expected hybrid-only rejection for $method." }
}

$deployed = Invoke-Azure resource show --resource-group $ResourceGroup --name $AppName `
    --resource-type 'Microsoft.App/containerApps' --api-version 2025-07-01 -o json | ConvertFrom-Json
$details = $deployed.properties
$revision = $details.latestReadyRevisionName
$scale = $details.template.scale
if (!$revision -or $revision -ne $details.latestRevisionName -or
    $scale.minReplicas -ne 0 -or $scale.maxReplicas -ne 1 -or
    $details.template.containers[0].image -ne $AppImage -or $details.template.initContainers[0].image -ne $IndexImage) {
    throw 'Azure revision, scale settings, or image digests differ from the release.'
}

$reports = Join-Path $PSScriptRoot '../reports/current-medcpt-download-v1'
New-Item -ItemType Directory -Force -Path $reports | Out-Null
$baseline = Join-Path $reports "azure-$revision.json"
[ordered]@{
    smoke_test = 'passed'
    verified_utc = [DateTime]::UtcNow.ToString('o')
    subscription_id = $account.id
    resource_group = $ResourceGroup
    url = $url
    revision = $revision
    app_image = $AppImage
    index_image = $IndexImage
    min_replicas = $scale.minReplicas
    max_replicas = $scale.maxReplicas
    pipeline = $config.pipeline
    snapshot = $config.snapshot
    indexed_trials = $config.indexed_trials
    candidate_count = $match.candidate_count
    result_count = $match.results.Count
    verified_trial_id = $trial.trial_id
    readiness_wait_seconds_after_deploy = $readinessWaitSeconds
    first_search_seconds_after_readiness = [math]::Round($search.Elapsed.TotalSeconds, 3)
    warm_search_seconds = @($warmSearchSeconds)
} | ConvertTo-Json | Set-Content -LiteralPath $baseline -Encoding utf8
Write-Host "Passed smoke test for $revision. Baseline saved to $baseline."
