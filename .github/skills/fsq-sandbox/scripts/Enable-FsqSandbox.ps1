# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

[CmdletBinding()]
param([Parameter(Mandatory = $true)][string]$ResultPath)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$principal = New-Object Security.Principal.WindowsPrincipal([Security.Principal.WindowsIdentity]::GetCurrent())
if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    throw 'Administrator approval is required. Run through an explicitly approved UAC prompt.'
}
$allowedRoot = [IO.Path]::GetFullPath((Join-Path $env:LOCALAPPDATA 'FSQ\Sandbox\prerequisites')) + '\'
$destination = [IO.Path]::GetFullPath($ResultPath)
if (-not $destination.StartsWith($allowedRoot, [StringComparison]::OrdinalIgnoreCase) -or [IO.Path]::GetDirectoryName($destination) + '\' -ne $allowedRoot) {
    throw 'ResultPath must be a new file directly under the current user LOCALAPPDATA\FSQ\Sandbox\prerequisites directory.'
}
if ([IO.Path]::GetExtension($destination) -ne '.json' -or (Test-Path -LiteralPath $destination)) {
    throw 'ResultPath must name an absent JSON file.'
}
$cursor = [IO.Path]::GetDirectoryName($destination)
while ($cursor) {
    if (Test-Path -LiteralPath $cursor) {
        $item = Get-Item -LiteralPath $cursor -Force
        if (-not $item.PSIsContainer -or ($item.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
            throw 'The result directory and its ancestors must not be links or files.'
        }
    }
    $parent = Split-Path -Parent $cursor
    if ($parent -eq $cursor) { break }
    $cursor = $parent
}
$null = New-Item -ItemType Directory -Path ([IO.Path]::GetDirectoryName($destination)) -Force
$result = [ordered]@{
    feature = 'Containers-DisposableClientVM'
    state = 'failed'
    restart_needed = $false
    checked_at = [DateTime]::UtcNow.ToString('o')
    message = ''
}
$exitCode = 0
try {
    $feature = Get-WindowsOptionalFeature -Online -FeatureName $result.feature -ErrorAction Stop
    if ($feature.State -eq 'Enabled') {
        $result.state = 'enabled'
        $result.message = 'Sandbox feature is already enabled. Verify launcher and nested virtualization separately.'
    } elseif ($feature.State -eq 'EnablePending' -or $feature.State -eq 'DisablePending') {
        $result.state = 'restart_required'
        $result.restart_needed = $true
        $result.message = 'A feature change is pending. Restart manually, then recheck; no restart was initiated.'
    } else {
        $operation = Enable-WindowsOptionalFeature -Online -FeatureName $result.feature -All -NoRestart -ErrorAction Stop
        $after = Get-WindowsOptionalFeature -Online -FeatureName $result.feature -ErrorAction Stop
        $result.restart_needed = [bool]$operation.RestartNeeded -or $after.State -eq 'EnablePending'
        if ($result.restart_needed) {
            $result.state = 'restart_required'
            $result.message = 'Sandbox feature preparation requires a manual restart. No restart was initiated.'
        } elseif ($after.State -eq 'Enabled') {
            $result.state = 'enabled'
            $result.message = 'Sandbox feature is enabled. Verify launcher and nested virtualization separately.'
        } else {
            throw "Sandbox feature did not become enabled: $($after.State)"
        }
    }
} catch {
    $result.message = $_.Exception.Message
    $exitCode = 1
}
$stream = [IO.File]::Open($destination, [IO.FileMode]::CreateNew, [IO.FileAccess]::Write, [IO.FileShare]::Read)
$writer = New-Object IO.StreamWriter($stream, (New-Object Text.UTF8Encoding($false)))
try { $writer.Write(($result | ConvertTo-Json)) } finally { $writer.Dispose() }
Write-Output ($result | ConvertTo-Json)
exit $exitCode
