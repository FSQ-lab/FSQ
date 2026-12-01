# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

$ErrorActionPreference = 'Stop'
if ($env:USERNAME -ne 'WDAGUtilityAccount' -or $env:USERPROFILE -ne 'C:\Users\WDAGUtilityAccount') {
    throw 'Edge baseline inspection is restricted to the Sandbox guest.'
}
$Executable = Join-Path ${env:ProgramFiles(x86)} 'Microsoft\Edge\Application\msedge.exe'
if (!(Test-Path -LiteralPath $Executable -PathType Leaf)) {
    throw 'Microsoft Edge is not installed in the guest.'
}
$Version = (Get-Item -LiteralPath $Executable).VersionInfo.FileVersion
@{
    application = 'msedge'
    version = $Version
    executable = $Executable
    exe_sha256 = (Get-FileHash -LiteralPath $Executable -Algorithm SHA256).Hash.ToLowerInvariant()
    source = 'stock_windows_sandbox'
} | ConvertTo-Json | Set-Content -LiteralPath 'C:\waa_exchange\application-baseline.json' -Encoding UTF8
