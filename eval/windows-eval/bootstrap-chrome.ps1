# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

$ErrorActionPreference = 'Stop'
if ([Security.Principal.WindowsIdentity]::GetCurrent().User.Value -ne 'S-1-5-18' -or
    !(Test-Path -LiteralPath 'C:\waa_exchange\chrome-request.json') -or
    !(Test-Path -LiteralPath 'C:\waa_chrome\manifest.json')) {
    throw 'Chrome installation is restricted to the owned Sandbox System context.'
}
$Code = 'chrome_artifact_invalid'
function Write-Stage($Stage) {
    @{stage=$Stage} | ConvertTo-Json | Set-Content -LiteralPath 'C:\waa_exchange\chrome-install-stage.json' -Encoding UTF8
}
try {
    Write-Stage 'validating_artifact'
    $Request = Get-Content -LiteralPath 'C:\waa_exchange\chrome-request.json' -Raw | ConvertFrom-Json
    $Id = [guid]::Parse($Request.sandbox_id).ToString()
    $ManifestPath = 'C:\waa_chrome\manifest.json'
    if ((Get-FileHash -LiteralPath $ManifestPath -Algorithm SHA256).Hash -ne $Request.manifest_sha256) {
        throw 'Chrome manifest changed.'
    }
    $Manifest = Get-Content -LiteralPath $ManifestPath -Raw | ConvertFrom-Json
    $Installer = Join-Path 'C:\waa_chrome' $Manifest.installer
    if ((Get-FileHash -LiteralPath $Installer -Algorithm SHA256).Hash -ne $Manifest.sha256) {
        throw 'Chrome installer changed.'
    }
    $Executable = Join-Path $env:ProgramFiles 'Google\Chrome\Application\chrome.exe'
    $Status = 'reused'
    if (!(Test-Path -LiteralPath $Executable -PathType Leaf)) {
        $Code = 'chrome_install_failed'
        Write-Stage 'copying_installer'
        $LocalInstaller = Join-Path $env:TEMP 'waa-chrome.msi'
        Copy-Item -LiteralPath $Installer -Destination $LocalInstaller
        if ((Get-FileHash -LiteralPath $LocalInstaller -Algorithm SHA256).Hash -ne $Manifest.sha256) {
            throw 'Guest-local MSI identity mismatch.'
        }
        Write-Stage 'installing'
        $Process = Start-Process -FilePath 'msiexec.exe' -ArgumentList @('/i', "`"$LocalInstaller`"", '/qn', '/norestart', '/log', "`"$env:TEMP\waa-chrome-install.log`"") -PassThru
        $Created = $Process.StartTime.ToUniversalTime().Ticks
        $Image = $Process.Path
        if ($Image -ne (Join-Path $env:SystemRoot 'System32\msiexec.exe')) {
            throw 'Unexpected installer process image.'
        }
        if (!$Process.WaitForExit(480000)) {
            $Current = Get-Process -Id $Process.Id -ErrorAction SilentlyContinue
            if ($null -ne $Current) {
                if ($Current.StartTime.ToUniversalTime().Ticks -ne $Created -or $Current.Path -ne $Image) {
                    throw 'Installer PID identity changed; no termination attempted.'
                }
                Stop-Process -Id $Current.Id -ErrorAction Stop
            }
            $Code = 'chrome_install_timeout'
            throw 'Chrome installation exceeded the guest preparation budget.'
        }
        $Process.Refresh()
        if ($Process.ExitCode -notin @(0, 3010) -or !(Test-Path -LiteralPath $Executable -PathType Leaf)) {
            throw 'Chrome MSI installation failed or did not create the expected executable.'
        }
        $Status = 'installed'
    }
    $Code = 'chrome_version_conflict'
    Write-Stage 'verifying_actual_version'
    $Version = (Get-Item -LiteralPath $Executable).VersionInfo.FileVersion
    if ($Version -ne $Manifest.version) {
        throw 'Actual Chrome executable version differs from the pinned MSI version.'
    }
    @{
        application = 'chrome'
        status = $Status
        version = $Version
        executable = $Executable
        exe_sha256 = (Get-FileHash -LiteralPath $Executable -Algorithm SHA256).Hash.ToLowerInvariant()
        installer_sha256 = $Manifest.sha256
        manifest_sha256 = $Request.manifest_sha256
        sandbox_id = $Id
    } | ConvertTo-Json | Set-Content -LiteralPath 'C:\waa_exchange\chrome-deployment.json' -Encoding UTF8
    Write-Stage 'ready'
} catch {
    @{
        status = 'blocked'
        code = $Code
        exception_type = $_.Exception.GetType().FullName
        hresult = $_.Exception.HResult
    } | ConvertTo-Json | Set-Content -LiteralPath 'C:\waa_exchange\chrome-deployment.json' -Encoding UTF8
    exit 1
}
