#requires -Version 7.0
$ErrorActionPreference = 'Stop'
$tokens = $null
$parseErrors = $null
$script = Join-Path $PSScriptRoot '../../scripts/sync_hybrid_release.ps1'
$ast = [Management.Automation.Language.Parser]::ParseFile($script, [ref]$tokens, [ref]$parseErrors)
if ($parseErrors) { throw ($parseErrors | Out-String) }
$function = $ast.Find({
    param($node)
    $node -is [Management.Automation.Language.FunctionDefinitionAst] -and $node.Name -eq 'Set-Deployment'
}, $false)
. ([scriptblock]::Create($function.Extent.Text))

$old = @{ app_image = 'app@sha256:old'; index_image = 'index@sha256:old' }
$appName = 'matcher-test'
$resourceId = '/subscriptions/test/resourceGroups/test/providers/Microsoft.App/containerApps/matcher-test'
$resource = '{"properties":{"configuration":{"activeRevisionsMode":"Single","registries":[{"server":"ghcr.io","passwordSecretRef":"ghcr"}]},"template":{"initContainers":[{"name":"seed-index","image":"index@sha256:old"}],"containers":[{"name":"matcher","image":"app@sha256:old"}],"scale":{"minReplicas":0,"maxReplicas":1}}}}' | ConvertFrom-Json
$record = @{ index_image = 'index@sha256:new' }
$script:submitted = $null

function Get-ReleaseResource { $resource }
function Get-DeployedImages { @{ revision = "$appName--$($script:submitted.properties.template.revisionSuffix)" } }
function Test-Deployment($revision, $index, $snapshot, $count) {
    if ($revision -cne (Get-DeployedImages).revision) { throw 'Incorrect verified revision' }
    if ($index -cne $record.index_image -or $snapshot -cne '2026-12-01' -or $count -ne 64869) {
        throw 'Incorrect hosted verification expectations'
    }
    'passed'
}
function az {
    if ($args[0] -ne 'rest' -or $args[2] -ne 'patch') { throw 'Expected an ARM PATCH' }
    $body = $args[([Array]::IndexOf($args, '--body') + 1)]
    $script:submitted = Get-Content -LiteralPath $body.Substring(1) -Raw | ConvertFrom-Json
    $global:LASTEXITCODE = 0
}

if ((Set-Deployment $record.index_image '2026-12-01' 64869) -cne 'passed') { throw 'Expected hosted verification' }
$template = $script:submitted.properties.template
if ($script:submitted.properties.PSObject.Properties.Name -contains 'configuration' -or
    $template.containers[0].image -ne $old.app_image -or $template.initContainers[0].image -ne $record.index_image -or
    $template.scale.minReplicas -ne 0 -or $template.scale.maxReplicas -ne 1 -or $template.revisionSuffix -cnotmatch '^db-[a-f0-9]{14}$') {
    throw 'The index deployment changed an unrelated Azure setting'
}
Write-Host 'Azure index-only revision preserves the app, scale and registry settings.'
