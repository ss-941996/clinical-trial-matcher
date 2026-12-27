#requires -Version 5.1
[CmdletBinding()]
param(
    [Parameter(Mandatory)][string]$RunDirectory
)
$ErrorActionPreference = 'Stop'
$root = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
$run = (Resolve-Path $RunDirectory).Path
$bundle = Join-Path $run 'serving-bundle'
$receipt = Get-Content -Raw -LiteralPath (Join-Path $run 'local-verification.json') | ConvertFrom-Json
$manifest = Join-Path $bundle 'manifest.json'
$hash = (Get-FileHash -LiteralPath $manifest -Algorithm SHA256).Hash.ToLowerInvariant()
if ($receipt.status -ne 'passed' -or $receipt.bundle_sha256 -cne $hash) {
    throw 'The bundle must match a passing local verification. Rerun the local rehearsal.'
}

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
    Write-Host "Local image verified: $imageId"

} catch {
    $record.error = $_.Exception.Message
    throw
} finally {
    try { Save-Outcome 'sync-result.json' $record } finally { $lock.Dispose() }
}
