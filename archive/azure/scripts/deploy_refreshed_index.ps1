#requires -Version 7.0
$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'verified_hybrid_index.ps1')
$root = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
$result = Get-Content (Join-Path $root 'data/current/weekly-refresh-result.json') -Raw | ConvertFrom-Json
if ($result.status -notin @('passed','skipped')) { throw 'The worker has no successful result.' }
$digest = $result.database_sha256
if ($digest -cnotmatch '^[a-f0-9]{64}$') { throw 'Invalid refresh database digest.' }
$version = Get-Content (Join-Path $root "reports/database-versions/$digest.json") -Raw | ConvertFrom-Json
$resourceGroup = 'rg-trial-matcher-demo'
$appName = 'trial-matcher-hybrid'
$json = & az resource show --resource-group $resourceGroup --name $appName `
    --resource-type Microsoft.App/containerApps --api-version 2025-07-01 --only-show-errors -o json
if ($LASTEXITCODE -ne 0) { throw 'Cannot read the current Azure release.' }
$resource = $json | ConvertFrom-Json
$active = Get-VerifiedHybridIndex $resource
$appImage = ($resource.properties.template.containers | Where-Object name -eq 'matcher').image
$previous = & (Join-Path $PSScriptRoot 'test_hybrid_release.ps1') -ResourceGroup $resourceGroup -AppName $appName `
    -ExpectedRevision $resource.properties.latestRevisionName -AppImage $appImage -IndexImage $active.index_image `
    -ExpectedSnapshot $active.snapshot -ExpectedTrialCount $active.indexed_trials
$run = Join-Path $root $version.run
$report = Join-Path $run 'cloud-previous-release.json'
$previous | ConvertTo-Json -Depth 10 | Set-Content -Encoding utf8 -LiteralPath $report
$tag = "ctgov-$($version.snapshot)-$($version.bundle_sha256)"
$expectedTagPrefix = "ghcr.io/ss-941996/clinical-trial-hybrid-index"
$remote = & docker buildx imagetools inspect "${expectedTagPrefix}:$tag" --format '{{json .Manifest.Digest}}' 2>$null
if ($LASTEXITCODE -eq 0 -and $active.index_image -eq "$expectedTagPrefix@$($remote | ConvertFrom-Json)") {
    Write-Host "Azure already serves the verified index $($active.index_image)"
    $previous | ConvertTo-Json -Depth 10 | Set-Content -Encoding utf8 -LiteralPath (Join-Path $run 'verified-release.json')
    return
}
& (Join-Path $PSScriptRoot 'sync_hybrid_release.ps1') -RunDirectory $run -Release -PreviousRelease $report
