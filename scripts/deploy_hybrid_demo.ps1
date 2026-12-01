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
    [string]$ExpectedSnapshot = '2026-11-19',
    [ValidateRange(1, 2147483647)]
    [int]$ExpectedTrialCount = 65160,
    [string]$ReportDirectory = (Join-Path $PSScriptRoot '../reports/current-medcpt-download-v1'),
    [switch]$UpdateAppOnly,
    [switch]$UseDockerLogin,
    [switch]$PublicImages
)

$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'verified_hybrid_index.ps1')

function Invoke-Azure {
    & az @args --only-show-errors
    if ($LASTEXITCODE -ne 0) {
        throw "Azure CLI failed with exit code $LASTEXITCODE."
    }
}

function Get-HybridAzureResource {
    $resource = Invoke-Azure resource show --resource-group $ResourceGroup --name $AppName `
        --resource-type 'Microsoft.App/containerApps' --api-version 2025-07-01 -o json | ConvertFrom-Json
    $resource
}

function Update-HybridAppImage {
    $resource = Get-HybridAzureResource
    $details = $resource.properties
    $matcher = $details.template.containers | Where-Object name -eq 'matcher'
    $index = $details.template.initContainers | Where-Object name -eq 'seed-index'
    $pipeline = $matcher.env | Where-Object name -eq 'TRIAL_PIPELINE'
    $scale = $details.template.scale
    $fqdn = $details.configuration.ingress.fqdn
    if (!$fqdn -or $details.configuration.activeRevisionsMode -ne 'Single' -or
        $pipeline.value -ne 'hybrid' -or $scale.minReplicas -ne 0 -or $scale.maxReplicas -ne 1 -or
        $index.image -notmatch '^ghcr\.io/ss-941996/clinical-trial-hybrid-index@sha256:[a-f0-9]{64}$') {
        throw 'The existing Container App must have the hybrid pipeline, a pinned hybrid index, and 0–1 replicas in single-revision mode.'
    }

    $verified = Get-VerifiedHybridIndex $resource
    if (($checkSnapshot -and $ExpectedSnapshot -ne $verified.snapshot) -or
        ($checkCount -and $ExpectedTrialCount -ne $verified.indexed_trials)) {
        throw 'Explicit expectations differ from the last verified index release.'
    }
    Write-Host "Using verified index $($index.image), snapshot $($verified.snapshot), $($verified.indexed_trials) trials."
    if ($matcher.image -ne $AppImage) {
        Invoke-Azure containerapp update --resource-group $ResourceGroup --name $AppName `
            --container-name matcher --image $AppImage -o none
    }
    $verified
}

function Get-GhcrDockerCredential {
    $configDirectory = if ($env:DOCKER_CONFIG) { $env:DOCKER_CONFIG } else { Join-Path $HOME '.docker' }
    $configPath = Join-Path $configDirectory 'config.json'
    $config = if (Test-Path -LiteralPath $configPath) {
        Get-Content -LiteralPath $configPath -Raw | ConvertFrom-Json -AsHashtable
    } else { @{} }
    $helper = $config.credHelpers.'ghcr.io' ?? $config.credsStore
    if (!$helper -and $IsWindows) { $helper = 'wincred' }
    if ($helper -notmatch '^[a-zA-Z0-9_-]+$') {
        throw 'A Docker credential helper for GHCR is required with -UseDockerLogin.'
    }
    $command = Get-Command "docker-credential-$helper" -CommandType Application -ErrorAction Stop
    try {
        $result = 'ghcr.io' | & $command.Source get 2>$null
        if ($LASTEXITCODE -ne 0) { throw 'Credential helper lookup failed.' }
        $saved = $result | ConvertFrom-Json
    } catch {
        throw "Docker has no usable GHCR credential. Run docker login ghcr.io --username $GhcrUsername and retry."
    }
    if ($saved.Username -ine $GhcrUsername -or !$saved.Secret) {
        throw "Docker is not signed in to GHCR with a token for $GhcrUsername. Sign in to that account and retry."
    }
    [pscredential]::new($saved.Username, (ConvertTo-SecureString $saved.Secret -AsPlainText -Force))
}

if ($UpdateAppOnly -and ($UseDockerLogin -or $PublicImages -or !$PSBoundParameters.ContainsKey('AppImage') -or
        $PSBoundParameters.ContainsKey('IndexImage'))) {
    throw 'Use -UpdateAppOnly with an explicit -AppImage. It uses the deployed index and registry configuration.'
}
if ($UseDockerLogin -and $PublicImages) {
    throw 'Choose either -UseDockerLogin or -PublicImages.'
}

function Deploy-HybridInfrastructure {
    $credential = $null
    $registryAuth = @{}
    if ($UseDockerLogin) {
        $credential = Get-GhcrDockerCredential
    } elseif (!$PublicImages) {
        $password = Read-Host "Paste the read-only GHCR classic token for $GhcrUsername" -AsSecureString
        if (!$password.Length) { throw 'A read-only GHCR token is required for private images.' }
        $credential = [pscredential]::new($GhcrUsername, $password)
        $registryAuth = @{ Authentication = 'Basic'; Credential = $credential }
    }

    foreach ($image in @($AppImage, $IndexImage)) {
        $repo, $digest = $image.Substring('ghcr.io/'.Length).Split('@')
        if ($UseDockerLogin) {
            $inspection = & docker buildx imagetools inspect $image
            if ($LASTEXITCODE -ne 0 -or !($inspection -match "^Digest:\s+$([regex]::Escape($digest))\s*$")) {
                throw "Docker could not verify the pinned manifest for $image. Check package read access before deploying."
            }
            Write-Host "Verified GHCR pull access for $repo using Docker."
            continue
        }
        $scope = [uri]::EscapeDataString("repository:${repo}:pull")
        $check = 'token exchange'
        try {
            $response = Invoke-RestMethod "https://ghcr.io/token?scope=$scope&service=ghcr.io" -TimeoutSec 30 @registryAuth
            $token = $response.access_token ?? $response.token
            if (!$token) { throw 'GHCR did not return a registry bearer token.' }
            $check = 'image manifest lookup'
            $manifest = Invoke-WebRequest -Uri "https://ghcr.io/v2/$repo/manifests/$digest" -TimeoutSec 30 -Headers @{
                Authorization = "Bearer $token"
                Accept = 'application/vnd.oci.image.manifest.v1+json, application/vnd.docker.distribution.manifest.v2+json'
            }
        } catch {
            $status = if ($_.Exception.Response) { [int]$_.Exception.Response.StatusCode } else { 'no response' }
            throw "GHCR $check failed for $image (HTTP $status). Verify that the classic token is active, has read:packages, and belongs to an account with read access to this package."
        } finally {
            $token = $null
            $response = $null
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
            $deployEnvironment.TRIAL_DEPLOY_GHCR_USER = $credential.UserName
            $deployEnvironment.TRIAL_DEPLOY_GHCR_TOKEN = $credential.GetNetworkCredential().Password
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
        if ($credential) { $credential.Password.Dispose() }
    }
    $url
}

if ($UpdateAppOnly) {
    $checkSnapshot = $PSBoundParameters.ContainsKey('ExpectedSnapshot')
    $checkCount = $PSBoundParameters.ContainsKey('ExpectedTrialCount')
    $release = Update-HybridAppImage
    $IndexImage = $release.index_image
    $ExpectedSnapshot = $release.snapshot
    $ExpectedTrialCount = $release.indexed_trials
} else {
    $account = Invoke-Azure account show -o json | ConvertFrom-Json
    $url = Deploy-HybridInfrastructure
}
$details = (Get-HybridAzureResource).properties
$report = & (Join-Path $PSScriptRoot 'test_hybrid_release.ps1') -ResourceGroup $ResourceGroup -AppName $AppName `
    -ExpectedRevision $details.latestRevisionName -AppImage $AppImage -IndexImage $IndexImage `
    -ExpectedSnapshot $ExpectedSnapshot -ExpectedTrialCount $ExpectedTrialCount
New-Item -ItemType Directory -Force -Path $ReportDirectory | Out-Null
$baseline = Join-Path $ReportDirectory "azure-$($report.revision).json"
if (!$UpdateAppOnly) {
    $report | Add-Member -NotePropertyName subscription_id -NotePropertyValue $account.id
    Set-VerifiedHybridIndex (Get-HybridAzureResource) $report
}
$report | ConvertTo-Json | Set-Content -LiteralPath $baseline -Encoding utf8
Write-Host "Passed smoke test for $($report.revision). Baseline saved to $baseline."
