# Release metadata shared between the index publisher and app-only CI.
function Get-VerifiedHybridIndex($Resource) {
    $image = ($Resource.properties.template.initContainers | Where-Object name -eq 'seed-index').image
    $tag = $Resource.tags.'verified-hybrid-index'
    if ($null -eq $tag) {
        # The first hosted release predates the shared Azure record.
        $first = Get-Content -Raw -LiteralPath (Join-Path $PSScriptRoot '../reports/current-medcpt-download-v1/azure-trial-matcher-hybrid--7hnfv4d.json') | ConvertFrom-Json
        if ($first.smoke_test -ne 'passed' -or $first.index_image -cne $image -or
            $first.url -ne "https://$($Resource.properties.configuration.ingress.fqdn)") {
            throw 'No passing index release record for this deployment. Complete the index release verification first.'
        }
        return $first
    }

    $parts = $tag -split ','
    $count = 0
    $date = [datetime]::MinValue
    if ($parts.Length -ne 3 -or $parts[0] -cnotmatch '^sha256:[0-9a-f]{64}$' -or
        $image -cne "ghcr.io/ss-941996/clinical-trial-hybrid-index@$($parts[0])" -or
        ![datetime]::TryParseExact($parts[1], 'yyyy-MM-dd', [cultureinfo]::InvariantCulture,
            [Globalization.DateTimeStyles]::None, [ref]$date) -or
        ![int]::TryParse($parts[2], [ref]$count) -or $count -lt 1) {
        throw 'Verified index metadata is invalid or differs from the deployed index. Resolve the index release before updating the app.'
    }
    [pscustomobject]@{ index_image = $image; snapshot = $parts[1]; indexed_trials = $count }
}

function Set-VerifiedHybridIndex($Resource, $Report) {
    $props = $Resource.properties
    $image = ($props.template.initContainers | Where-Object name -eq 'seed-index').image
    if ($Report.smoke_test -ne 'passed' -or $Report.index_image -cne $image -or
        $props.latestRevisionName -ne $Report.revision -or $props.latestReadyRevisionName -ne $Report.revision) {
        throw 'Cannot record an index without a passing check for the current ready revision.'
    }
    $digest = $image.Split('@')[-1]
    $value = "$digest,$($Report.snapshot),$($Report.indexed_trials)"
    if ($Resource.tags.'verified-hybrid-index' -ceq $value) { return }
    & az tag update --resource-id $Resource.id --operation Merge --tags "verified-hybrid-index=$value" --only-show-errors -o none
    if ($LASTEXITCODE -ne 0) { throw 'Failed to persist verified index metadata in Azure.' }
}
