# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

$ErrorActionPreference = 'Stop'
if ($env:USERNAME -ne 'WDAGUtilityAccount' -or $env:USERPROFILE -ne 'C:\Users\WDAGUtilityAccount') {
    throw 'Chrome user baseline is restricted to the Sandbox guest.'
}
$Executable = Join-Path $env:ProgramFiles 'Google\Chrome\Application\chrome.exe'
if (!(Test-Path -LiteralPath $Executable -PathType Leaf)) {
    throw 'The verified guest Chrome executable is missing.'
}
$Profile = Join-Path $env:USERPROFILE 'waa-chrome-profile'
$Original = Join-Path $env:LOCALAPPDATA 'Google\Chrome\User Data'
New-Item -ItemType Directory -Force -Path $Profile | Out-Null
New-Item -ItemType Directory -Force -Path (Split-Path -Parent $Original) | Out-Null
if (Test-Path -LiteralPath $Original) {
    throw 'Unexpected preexisting Chrome user profile; no profile is overwritten.'
}
New-Item -ItemType Junction -Path $Original -Target $Profile | Out-Null
@{
    application = 'chrome'
    version = (Get-Item -LiteralPath $Executable).VersionInfo.FileVersion
    executable = $Executable
    exe_sha256 = (Get-FileHash -LiteralPath $Executable -Algorithm SHA256).Hash.ToLowerInvariant()
    source = 'verified_google_enterprise_msi'
    profile_directory = $Profile
    profile_compatibility = 'Chrome136plus_remote_debugging_requires_nondefault_profile; original getter path is a guest junction'
} | ConvertTo-Json | Set-Content -LiteralPath 'C:\waa_exchange\application-baseline.json' -Encoding UTF8
