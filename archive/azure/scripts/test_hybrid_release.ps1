#requires -Version 7.0
[CmdletBinding()]
param(
    [Parameter(Mandatory)][string]$ResourceGroup,
    [Parameter(Mandatory)][string]$AppName,
    [Parameter(Mandatory)][string]$ExpectedRevision,
    [Parameter(Mandatory)][string]$AppImage,
    [Parameter(Mandatory)][string]$IndexImage,
    [Parameter(Mandatory)][string]$ExpectedSnapshot,
    [Parameter(Mandatory)][ValidateRange(1,2147483647)][int]$ExpectedTrialCount
)
$ErrorActionPreference = 'Stop'
function Invoke-Azure {
    & az @args --only-show-errors
    if ($LASTEXITCODE -ne 0) {
        throw "Azure CLI failed with exit code $LASTEXITCODE."
    }
}

function Get-HybridAzureApp {
    $resource = Invoke-Azure resource show --resource-group $ResourceGroup --name $AppName `
        --resource-type 'Microsoft.App/containerApps' --api-version 2025-07-01 -o json | ConvertFrom-Json
    $resource.properties
}

$details = Get-HybridAzureApp
if ($details.latestRevisionName -ne $ExpectedRevision) { throw 'Expected revision is not the latest revision.' }
$url = "https://$($details.configuration.ingress.fqdn)"
Write-Host "Waiting for $url to become ready."

$startup = [Diagnostics.Stopwatch]::StartNew()
do {
    $details = Get-HybridAzureApp
    $revisionReady = $details.latestReadyRevisionName -and
            $details.latestReadyRevisionName -eq $ExpectedRevision -and
            $details.latestRevisionName -eq $ExpectedRevision -and
            ($details.template.containers | Where-Object name -eq 'matcher').image -eq $AppImage
    try {
        $ready = $revisionReady -and (Invoke-RestMethod "$url/health/ready" -TimeoutSec 15).status -eq 'ready'
    } catch {
        $ready = $false
    }
    if (!$ready) { Start-Sleep -Seconds 5 }
} until ($ready -or $startup.Elapsed.TotalMinutes -ge 10)
if (!$ready) { throw "Timed out waiting for $url/health/ready." }
$readinessWaitSeconds = [math]::Round($startup.Elapsed.TotalSeconds, 2)

$config = Invoke-RestMethod "$url/config" -TimeoutSec 30
if ($config.pipeline -ne 'lexical_medcpt_rrf' -or !$config.hybrid_only -or $config.reranking_available -or
    $config.snapshot -ne $ExpectedSnapshot -or $config.indexed_trials -ne $ExpectedTrialCount) {
    throw "The deployed pipeline or collection differs from the release (expected hybrid, $ExpectedSnapshot, $ExpectedTrialCount trials)."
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
    $rejected = Invoke-WebRequest "$url/match" -Method Post -ContentType 'application/json' -Body ($body | ConvertTo-Json) -SkipHttpErrorCheck -TimeoutSec 30
    if ($rejected.StatusCode -ne 422) { throw "Expected hybrid-only rejection for $method." }
}

$details = Get-HybridAzureApp
$revision = $details.latestReadyRevisionName
$scale = $details.template.scale
if ($revision -ne $ExpectedRevision -or $revision -ne $details.latestRevisionName -or
    $scale.minReplicas -ne 0 -or $scale.maxReplicas -ne 1 -or
    ($details.template.containers | Where-Object name -eq 'matcher').image -ne $AppImage -or
    ($details.template.initContainers | Where-Object name -eq 'seed-index').image -ne $IndexImage) {
    throw 'Azure revision, scale settings, or image digests differ from the release.'
}

$report = [ordered]@{
    smoke_test = 'passed'
    verified_utc = [DateTime]::UtcNow.ToString('o')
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
}
[pscustomobject]$report
