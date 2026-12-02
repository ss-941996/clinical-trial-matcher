#requires -Version 5.1
[CmdletBinding()]
param(
    [Parameter(Mandatory)][string]$RunDirectory,
    [switch]$Release,
    [string]$PreviousRelease
)
$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'verified_hybrid_index.ps1')
$root = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
$run = (Resolve-Path $RunDirectory).Path
$bundle = Join-Path $run 'serving-bundle'
$receipt = Get-Content -Raw -LiteralPath (Join-Path $run 'local-verification.json') | ConvertFrom-Json
$manifest = Join-Path $bundle 'manifest.json'
$hash = (Get-FileHash -LiteralPath $manifest -Algorithm SHA256).Hash.ToLowerInvariant()
if ($receipt.status -ne 'passed' -or $receipt.bundle_sha256 -cne $hash) {
    throw 'The bundle must match a passing local verification. Rerun the local rehearsal.'
}
if ($Release -and !$PreviousRelease) { throw 'A previous verified Azure report is required for release.' }

function Docker-Output {
    & docker @args
    if ($LASTEXITCODE -ne 0) { throw "Docker failed during $($args[0])." }
}
function Save-Outcome($name, $value) {
    $target = Join-Path $run $name
    [IO.File]::WriteAllText("$target.tmp", ($value | ConvertTo-Json -Depth 8))
    if ([IO.File]::Exists($target)) {
        [IO.File]::Replace("$target.tmp", $target, [Management.Automation.Language.NullString]::Value)
    } else {
        [IO.File]::Move("$target.tmp", $target)
    }
}
function Get-ReleaseResource {
    $resource = & az resource show --ids $resourceId --api-version 2025-07-01 --only-show-errors -o json
    if ($LASTEXITCODE -ne 0) { throw 'Azure revision lookup failed.' }
    $resource | ConvertFrom-Json
}
function Get-DeployedImages {
    $properties = (Get-ReleaseResource).properties
    [pscustomobject]@{
        app = ($properties.template.containers | Where-Object name -eq 'matcher').image
        index = ($properties.template.initContainers | Where-Object name -eq 'seed-index').image
        revision = $properties.latestRevisionName
    }
}
function Test-Deployment($revision, $index, $snapshot, $count) {
    $report = & (Join-Path $PSScriptRoot 'test_hybrid_release.ps1') -ResourceGroup $old.resource_group -AppName $appName `
        -ExpectedRevision $revision -AppImage $old.app_image -IndexImage $index -ExpectedSnapshot $snapshot -ExpectedTrialCount $count
    Set-VerifiedHybridIndex (Get-ReleaseResource) $report
    $report
}
function Set-Deployment($index, $snapshot, $count) {
    $resource = Get-ReleaseResource
    $template = $resource.properties.template
    $seed = @($template.initContainers | Where-Object name -eq 'seed-index')
    $app = @($template.containers | Where-Object name -eq 'matcher')
    if ($resource.properties.configuration.activeRevisionsMode -ne 'Single' -or
        $seed.Count -ne 1 -or $app.Count -ne 1 -or $app[0].image -ne $old.app_image -or
        $seed[0].image -notin @($old.index_image, $record.index_image)) {
        throw 'Azure changed before the index-only update.'
    }
    $seed[0].image = $index
    $suffix = 'db-' + [guid]::NewGuid().ToString('N').Substring(0, 14)
    $template | Add-Member -NotePropertyName revisionSuffix -NotePropertyValue $suffix -Force
    $expectedRevision = "$appName--$suffix"
    $bodyFile = [IO.Path]::GetTempFileName()
    try {
        $body = @{ properties = @{ template = $template } } | ConvertTo-Json -Depth 50
        [IO.File]::WriteAllText($bodyFile, $body)
        & az rest --method patch --url "https://management.azure.com${resourceId}?api-version=2025-07-01" `
            --body "@$bodyFile" --only-show-errors -o none
        if ($LASTEXITCODE -ne 0) { throw 'Azure index revision update failed.' }
    } finally {
        [IO.File]::Delete($bodyFile)
    }
    $deadline = [DateTime]::UtcNow.AddMinutes(5)
    do {
        $current = Get-DeployedImages
        if ($current.revision -eq $expectedRevision) {
            return Test-Deployment $expectedRevision $index $snapshot $count
        }
        Start-Sleep -Seconds 5
    } while ([DateTime]::UtcNow -lt $deadline)
    throw 'Azure did not expose the requested index revision.'
}

$version = "ctgov-$($receipt.snapshot)-$hash"
$tag = "clinical-trial-hybrid-index:$version"
$record = [ordered]@{
    snapshot = $receipt.snapshot
    dataTimestamp = $receipt.search.registry_timestamp
    indexed_trials = $receipt.search.records
    source_sha256 = $receipt.source_sha256
    bundle_sha256 = $hash
    local_tag = $tag
    stage = 'build'
}
# Share the refresh worker's outer lock so packaging cannot race a rehearsal.
$lock = [IO.File]::Open((Join-Path $run 'local-refresh.lock'), 'OpenOrCreate', 'ReadWrite', 'None')
try {
    if ((Get-FileHash $manifest).Hash.ToLowerInvariant() -cne $hash) { throw 'Bundle changed before packaging.' }
    $versionContext = Join-Path $root 'demo/index-image'
    Write-Host "Building $tag from the verified bundle"
    Docker-Output buildx build --platform linux/amd64 --load --build-context "serving_bundle=$bundle" `
        --file (Join-Path $versionContext 'Dockerfile.hybrid') --tag $tag $versionContext | Out-Host
    $imageId = (Docker-Output image inspect --format '{{.Id}}' $tag).Trim()
    $actual = Docker-Output run --rm --network none --entrypoint sha256sum $imageId /payload/manifest.json
    if (($actual -split '\s+')[0] -cne $hash) { throw 'Packaged image differs from the verified bundle.' }
    $record.local_image_id = $imageId
    $record.stage = 'local_image_verified'
    Save-Outcome 'local-image.json' $record
    if (!$Release) { Write-Host "Local image verified: $imageId"; return }

    $old = Get-Content -LiteralPath $PreviousRelease -Raw | ConvertFrom-Json
    if ($old.smoke_test -ne 'passed' -or !$old.revision -or !$old.resource_group -or !$old.url) {
        throw 'Previous release must be a passing hosted verification report.'
    }
    $appName = $old.revision -replace '--[^/]+$',''
    $resource = & az resource show --resource-group $old.resource_group --name $appName --resource-type Microsoft.App/containerApps --only-show-errors -o json
    if ($LASTEXITCODE -ne 0) { throw 'Cannot locate the previous deployment.' }
    $target = $resource | ConvertFrom-Json
    $resourceId = $target.id
    if ("https://$($target.properties.configuration.ingress.fqdn)" -ne $old.url) { throw 'Baseline targets another app.' }
    $deployed = Get-DeployedImages
    $priorCandidate = Join-Path $run 'published-index.json'
    if (Test-Path -LiteralPath $priorCandidate) {
        $prior = Get-Content -LiteralPath $priorCandidate -Raw | ConvertFrom-Json
    }
    $alreadyCandidate = $prior -and $prior.bundle_sha256 -eq $hash -and $prior.index_image -eq $deployed.index
    if ($deployed.app -ne $old.app_image -or (!$alreadyCandidate -and $deployed.index -ne $old.index_image)) {
        throw 'The deployed digests differ from the expected baseline. Reconcile the current release first.'
    }
    if ($prior -and $prior.bundle_sha256 -eq $hash -and $prior.local_image_id -eq $imageId) {
        $index = $prior.index_image
    } else {
        $record.stage = 'publish'
        $index = & (Join-Path $PSScriptRoot 'publish_hybrid_images.ps1') -Owner ss-941996 -IndexOnly `
            -IndexVersion $version -ExpectedImageId $imageId
    }
    if ($index -cnotmatch '^ghcr\.io/ss-941996/clinical-trial-hybrid-index@sha256:[a-f0-9]{64}$') {
        throw 'Invalid published index digest.'
    }
    $record.index_image = $index
    $record.app_image = $old.app_image
    $record.previous_revision = $old.revision
    $record.previous_index_image = $old.index_image
    $record.stage = 'published'
    Save-Outcome 'published-index.json' $record
    try {
        $record.stage = 'deploy_and_verify'
        $verified = if ($deployed.index -ne $index) {
            Set-Deployment $index $receipt.snapshot $receipt.search.records
        } else {
            Test-Deployment $deployed.revision $index $receipt.snapshot $receipt.search.records
        }
        foreach ($field in 'source_sha256','bundle_sha256','dataTimestamp','previous_revision','previous_index_image') {
            $verified | Add-Member -NotePropertyName $field -NotePropertyValue $record[$field]
        }
        Save-Outcome 'verified-release.json' $verified
        $record.stage = 'hosted_verified'
    } catch {
        $failure = $_
        $current = Get-DeployedImages
        if ($current.app -ne $old.app_image -or $current.index -notin @($index,$old.index_image)) {
            throw 'Azure changed independently during rollout. Inspect the active revision before recovery.'
        }
        $record.stage = 'rollback'
        $restored = if ($current.index -ne $old.index_image) {
            Set-Deployment $old.index_image $old.snapshot $old.indexed_trials
        } else {
            Test-Deployment $current.revision $old.index_image $old.snapshot $old.indexed_trials
        }
        Save-Outcome 'rollback-verification.json' $restored
        $record.stage = 'previous_release_verified'
        throw $failure
    }
} catch {
    $record.error = $_.Exception.Message
    throw
} finally {
    try { Save-Outcome 'sync-result.json' $record } finally { $lock.Dispose() }
}
