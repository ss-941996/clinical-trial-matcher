# Offline regression for the app-only workflow. All Azure and HTTP calls are simulated.
#requires -Version 7.0
$ErrorActionPreference = 'Stop'
$scripts = Join-Path $PSScriptRoot '../../scripts'
. (Join-Path $scripts 'verified_hybrid_index.ps1')
$first = Get-Content -Raw (Join-Path $scripts '../reports/current-medcpt-download-v1/azure-trial-matcher-hybrid--7hnfv4d.json') | ConvertFrom-Json
$newDigest = 'sha256:' + ('a' * 64)
$newIndex = "ghcr.io/ss-941996/clinical-trial-hybrid-index@$newDigest"
$newApp = 'ghcr.io/ss-941996/clinical-trial-matcher@sha256:' + ('b' * 64)
$mockAzureResource = @{
    id = '/simulated/resource'; tags = @{}; properties = @{
        latestRevisionName = 'r1'; latestReadyRevisionName = 'r1'
        configuration = @{ activeRevisionsMode = 'Single'; ingress = @{ fqdn = ([uri]$first.url).Host } }
        template = @{ containers = @(@{name='matcher';image=$first.app_image;env=@(@{name='TRIAL_PIPELINE';value='hybrid'})})
            initContainers = @(@{name='seed-index';image=$first.index_image}); scale = @{minReplicas=0;maxReplicas=1} }
    }
}
$state = @{ updates=0; count=70123 }
function az {
    $global:LASTEXITCODE = 0
    switch ($args[0]) {
        'resource' { return ($mockAzureResource | ConvertTo-Json -Depth 10) }
        'tag' { $mockAzureResource.tags.'verified-hybrid-index' = ($args[$args.IndexOf('--tags')+1] -split '=',2)[1] }
        'containerapp' {
            $state.updates++
            $mockAzureResource.properties.template.containers[0].image = $newApp
            $mockAzureResource.properties.latestRevisionName = $mockAzureResource.properties.latestReadyRevisionName = 'r2'
        }
        default { throw "Unexpected CLI invocation: $args" }
    }
}
function Invoke-RestMethod($Uri,$Body,$Method,$TimeoutSec,$ContentType) {
    switch (([uri]$Uri).AbsolutePath) {
        '/health/ready' { return @{status='ready'} }
        '/config' { return @{pipeline='lexical_medcpt_rrf';hybrid_only=$true;snapshot='2026-12-01';indexed_trials=$state.count} }
        '/match' { return @{pipeline='lexical_medcpt_rrf';rerank_scored_pairs=0;candidate_count=200;results=@(1..10 | ForEach-Object {
            $id='NCT{0:d8}' -f $_
            [pscustomobject]@{trial_id=$id;title='Trial';eligibility_text='Adults';eligibility_status='not_assessed'
                match_explanation=@{lexical_rank=$_};registry_url="https://clinicaltrials.gov/study/$id"}
        })} }
        default { throw "Unexpected URL: $Uri" }
    }
}
function Start-Sleep { throw "Unexpected readiness retry in simulated deployment" }
function Invoke-WebRequest($Uri,$Body,$Method,$TimeoutSec,$ContentType,[switch]$SkipHttpErrorCheck) { @{StatusCode=422} }
function Expect-Failure([scriptblock]$Action, $Pattern) {
    try { & $Action } catch { if ($_.Exception.Message -like $Pattern) { return }; throw }
    throw "Expected failure matching $Pattern"
}
$dir = New-Item -ItemType Directory -Path (Join-Path ([IO.Path]::GetTempPath()) ([guid]::NewGuid().ToString()))
try {
    if ((Get-VerifiedHybridIndex $mockAzureResource).snapshot -ne $first.snapshot) { throw 'Baseline lookup failed' }
    $mockAzureResource.properties.template.initContainers[0].image = $newIndex
    $invoke = { & (Join-Path $scripts 'deploy_hybrid_demo.ps1') -UpdateAppOnly -AppImage $newApp -ReportDirectory $dir.FullName }
    Expect-Failure $invoke 'No passing index release*'
    $report = @{revision='r1';snapshot='2026-12-01';indexed_trials=70123;index_image=$newIndex;smoke_test='failed'}
    Expect-Failure { Set-VerifiedHybridIndex $mockAzureResource $report } 'Cannot record*'
    $report.smoke_test = 'passed'
    Set-VerifiedHybridIndex $mockAzureResource $report
    $tag = $mockAzureResource.tags.'verified-hybrid-index'
    $mockAzureResource.tags.'verified-hybrid-index' = $tag.Replace($newDigest,'sha256:'+('c'*64))
    Expect-Failure $invoke 'Verified index metadata*'
    if ($state.updates -ne 0) { throw 'Updated app before validating the index metadata' }
    $mockAzureResource.tags.'verified-hybrid-index' = $tag
    & $invoke
    $actual = Get-Content -Raw (Join-Path $dir.FullName 'azure-r2.json') | ConvertFrom-Json
    if ($actual.index_image -ne $newIndex -or $actual.indexed_trials -ne 70123 -or $actual.snapshot -ne '2026-12-01') {
        throw 'Smoke report lost the verified index identity'
    }
    $state.count = 70122
    Expect-Failure $invoke 'The deployed pipeline or collection differs*'
    $mockAzureResource.properties.template.initContainers[0].image = $first.index_image
    $report = $first.psobject.Copy()
    $report.revision = 'r2'
    Set-VerifiedHybridIndex $mockAzureResource $report
    if ((Get-VerifiedHybridIndex $mockAzureResource).indexed_trials -ne $first.indexed_trials) { throw 'Rollback metadata mismatch' }
    Write-Host 'Verified release handoff regression passed.'
} finally {
    $generatedReport = Join-Path $dir.FullName 'azure-r2.json'
    [IO.File]::Delete($generatedReport)
    [IO.Directory]::Delete($dir.FullName)
}
