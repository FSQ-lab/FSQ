# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

$ErrorActionPreference = 'Stop'
$User = [Security.Principal.WindowsIdentity]::GetCurrent()
$IsGuestUser = $User.Name.Split('\')[-1] -eq 'WDAGUtilityAccount' -and
    $env:USERPROFILE -eq 'C:\Users\WDAGUtilityAccount'
$IsGuestSystem = $User.User.Value -eq 'S-1-5-18' -and
    (Test-Path -LiteralPath 'C:\waa_exchange\notepad-request.json') -and
    (Test-Path -LiteralPath 'C:\waa_notepad\manifest.json')
if (!$IsGuestUser -and !$IsGuestSystem) {
    throw 'Notepad preparation is restricted to the Sandbox guest.'
}

$Source = 'C:\waa_notepad'
$Destination = Join-Path $env:SystemRoot 'System32'
$ResultPath = 'C:\waa_exchange\notepad-deployment.json'
$Code = 'artifact_validation_failed'
$Stage = 'validate_artifact'
$CurrentFile = $null
try {
    $Request = Get-Content -LiteralPath 'C:\waa_exchange\notepad-request.json' -Raw | ConvertFrom-Json
    $SandboxId = [guid]::Parse($Request.sandbox_id).ToString()
    $ManifestPath = Join-Path $Source 'manifest.json'
    if ((Get-FileHash -LiteralPath $ManifestPath -Algorithm SHA256).Hash -ne $Request.manifest_sha256) {
        throw 'Notepad manifest identity changed.'
    }
    $Manifest = Get-Content -LiteralPath $ManifestPath -Raw | ConvertFrom-Json
    $Binary = @($Manifest.files | Where-Object { $_.path -eq 'notepad.exe' })
    if ($Binary.Count -ne 1 -or $Manifest.version -notmatch '^\d+\.\d+\.\d+\.\d+$') {
        throw 'Invalid pinned Notepad artifact.'
    }
    foreach ($File in $Manifest.files) {
        $InputPath = [IO.Path]::GetFullPath((Join-Path $Source $File.path))
        if (!$InputPath.StartsWith("$Source\", [StringComparison]::OrdinalIgnoreCase) -or
            (Get-FileHash -LiteralPath $InputPath -Algorithm SHA256).Hash -ne $File.sha256) {
            throw 'Shared Notepad file identity changed.'
        }
    }
    $Executable = Join-Path $Destination 'notepad.exe'
    $Status = 'reused'
    if (Test-Path -LiteralPath $Executable -PathType Leaf) {
        $Code = 'installed_notepad_version_conflict'
        $ActualVersion = (Get-Item -LiteralPath $Executable).VersionInfo.FileVersion.Split(' ')[0]
        if ($ActualVersion -ne $Manifest.version -or
            (Get-FileHash -LiteralPath $Executable -Algorithm SHA256).Hash -ne $Binary[0].sha256) {
            throw 'Existing Notepad does not match the pinned version; it will not be silently replaced.'
        }
    } else {
        $Code = 'notepad_deployment_failed'
        foreach ($File in $Manifest.files) {
            $Stage = 'copy_file'
            $CurrentFile = $File.path
            $OutputPath = [IO.Path]::GetFullPath((Join-Path $Destination $File.path))
            if (!$OutputPath.StartsWith("$Destination\", [StringComparison]::OrdinalIgnoreCase)) {
                throw 'Unsafe Notepad output path.'
            }
            New-Item -ItemType Directory -Force -Path ([IO.Path]::GetDirectoryName($OutputPath)) | Out-Null
            if (Test-Path -LiteralPath $OutputPath -PathType Leaf) {
                if ((Get-FileHash -LiteralPath $OutputPath -Algorithm SHA256).Hash -eq $File.sha256) {
                    continue
                }
                $Code = 'installed_notepad_resource_conflict'
                throw 'Existing Windows resource differs from the pinned artifact; it will not be overwritten.'
            }
            Copy-Item -LiteralPath (Join-Path $Source $File.path) -Destination $OutputPath
        }
        $Status = 'installed'
        $Stage = 'register_text_association'
        $CurrentFile = $null
        $Association = 'HKLM:\Software\Classes\txtfile\shell\open\command'
        New-Item -Path $Association -Force | Out-Null
        Set-Item -LiteralPath $Association -Value "`"$Executable`" `"%1`""
        New-Item -Path 'HKLM:\Software\Classes\.txt' -Force | Out-Null
        Set-Item -LiteralPath 'HKLM:\Software\Classes\.txt' -Value 'txtfile'
    }
    $Code = 'deployed_notepad_identity_mismatch'
    $Stage = 'verify_deployment'
    $ActualVersion = (Get-Item -LiteralPath $Executable).VersionInfo.FileVersion.Split(' ')[0]
    $ActualHash = (Get-FileHash -LiteralPath $Executable -Algorithm SHA256).Hash.ToLowerInvariant()
    if ($ActualVersion -ne $Manifest.version -or $ActualHash -ne $Binary[0].sha256) {
        throw 'Deployed Notepad identity does not match the pinned artifact.'
    }
    foreach ($File in $Manifest.files) {
        if ((Get-FileHash -LiteralPath (Join-Path $Destination $File.path) -Algorithm SHA256).Hash -ne $File.sha256) {
            throw 'Deployed Notepad resource identity does not match the pinned artifact.'
        }
    }
    @{
        status = $Status
        version = $ActualVersion
        exe_sha256 = $ActualHash
        executable = $Executable
        sandbox_id = $SandboxId
        manifest_sha256 = $Request.manifest_sha256
    } | ConvertTo-Json | Set-Content -LiteralPath $ResultPath -Encoding UTF8
} catch {
    @{
        status = 'blocked'
        code = $Code
        stage = $Stage
        file = $CurrentFile
        exception_type = $_.Exception.GetType().FullName
        hresult = $_.Exception.HResult
        category = [string]$_.CategoryInfo.Category
        action = 'Check the pinned artifact, existing version and guest deployment permissions; no replacement or fallback was used.'
    } | ConvertTo-Json | Set-Content -LiteralPath $ResultPath -Encoding UTF8
    exit 1
}
