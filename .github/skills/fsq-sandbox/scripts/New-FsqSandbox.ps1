# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)][string]$PythonInstaller,
    [Parameter(Mandatory = $true)][ValidatePattern('^[a-fA-F0-9]{64}$')][string]$PythonInstallerSha256,
    [Parameter(Mandatory = $true)][string]$WheelDirectory,
    [string]$OutputRoot = (Join-Path $env:LOCALAPPDATA 'FSQ\Sandbox'),
    [ValidateRange(4096, 32768)][int]$MemoryMB = 8192,
    [string]$Goal,
    [switch]$Launch
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

function Assert-RegularPath([string]$Path, [bool]$Directory) {
    $item = Get-Item -LiteralPath $Path -Force
    if ($item.PSIsContainer -ne $Directory -or ($item.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
        throw "Expected a non-link path of the required type: $Path"
    }
    return $item
}

$installer = Assert-RegularPath $PythonInstaller $false
if ($installer.Extension -ne '.exe') { throw 'Supply a Python full offline .exe installer.' }
if ((Get-FileHash -LiteralPath $installer.FullName -Algorithm SHA256).Hash -ne $PythonInstallerSha256) {
    throw 'Python installer SHA-256 does not match the approved digest.'
}
$wheelRoot = Assert-RegularPath $WheelDirectory $true
$wheels = @(Get-ChildItem -LiteralPath $wheelRoot.FullName -File -Filter '*.whl')
if ($wheels.Count -eq 0) { throw 'The offline wheel directory is empty.' }
foreach ($wheel in $wheels) { $null = Assert-RegularPath $wheel.FullName $false }
$fsqWheels = @($wheels | Where-Object { $_.Name -match '^fsq_agent-[^-]+-.*\.whl$' })
if ($fsqWheels.Count -ne 1) { throw 'Supply exactly one fsq_agent wheel plus all its offline dependencies.' }
$null = Assert-RegularPath (Join-Path $PSScriptRoot 'Initialize-FsqSandbox.ps1') $false
$null = Assert-RegularPath (Join-Path $PSScriptRoot 'Invoke-FsqNativeProcess.ps1') $false

if ($Launch) {
    $launcher = Get-Command WindowsSandbox.exe -ErrorAction SilentlyContinue
    if (-not $launcher) {
        throw 'Windows Sandbox is unavailable. Have an administrator enable Containers-DisposableClientVM and complete any required reboot, then retry.'
    }
    if (Get-Process -Name WindowsSandbox, WindowsSandboxClient -ErrorAction SilentlyContinue) {
        throw 'A Sandbox client is already running. Do not close or replace it automatically.'
    }
    if (Get-Command wsb.exe -ErrorAction SilentlyContinue) {
        throw 'This host has the newer wsb lifecycle API. Inspect wsb list and obtain launch confirmation before opening the generated configuration; use preparation without -Launch.'
    }
}

if (-not [IO.Path]::IsPathRooted($OutputRoot)) { throw 'OutputRoot must be an absolute local path.' }
$root = [IO.Path]::GetFullPath($OutputRoot)
if ($root.StartsWith('\\')) { throw 'Use a local output directory, not a network share.' }
$cursor = $root
while ($cursor) {
    if (Test-Path -LiteralPath $cursor) { $null = Assert-RegularPath $cursor $true }
    $parent = Split-Path -Parent $cursor
    if ($parent -eq $cursor) { break }
    $cursor = $parent
}
$null = New-Item -ItemType Directory -Path $root -Force
$runRoot = Join-Path $root ('run-' + [DateTime]::UtcNow.ToString('yyyyMMddTHHmmssZ') + '-' + [Guid]::NewGuid().ToString('N'))
$inputPath = Join-Path $runRoot 'input'
$outputPath = Join-Path $runRoot 'output'
$null = New-Item -ItemType Directory -Path $inputPath
$null = New-Item -ItemType Directory -Path $outputPath
$stagedWheels = Join-Path $inputPath 'wheels'
$null = New-Item -ItemType Directory -Path $stagedWheels
Copy-Item -LiteralPath $installer.FullName -Destination (Join-Path $inputPath 'python-installer.exe')
Copy-Item -LiteralPath (Join-Path $PSScriptRoot 'Initialize-FsqSandbox.ps1') -Destination $inputPath
Copy-Item -LiteralPath (Join-Path $PSScriptRoot 'Invoke-FsqNativeProcess.ps1') -Destination $inputPath
foreach ($wheel in $wheels) { Copy-Item -LiteralPath $wheel.FullName -Destination $stagedWheels }
if ((Get-FileHash -LiteralPath (Join-Path $inputPath 'python-installer.exe') -Algorithm SHA256).Hash -ne $PythonInstallerSha256) {
    throw "Installer changed while staging. Do not launch this bundle: $runRoot"
}
$hashes = @(
    Get-ChildItem -LiteralPath $inputPath -File -Recurse | ForEach-Object {
        [ordered]@{
            path = $_.FullName.Substring($inputPath.Length + 1)
            sha256 = (Get-FileHash -LiteralPath $_.FullName -Algorithm SHA256).Hash
        }
    }
)
$manifest = [ordered]@{ schema = 1; fsq_wheel = $fsqWheels[0].Name; goal = $Goal; files = $hashes }
$utf8 = New-Object Text.UTF8Encoding($false)
[IO.File]::WriteAllText((Join-Path $inputPath 'manifest.json'), ($manifest | ConvertTo-Json -Depth 6), $utf8)

$xml = New-Object Xml.XmlDocument
$config = $xml.CreateElement('Configuration')
$null = $xml.AppendChild($config)
foreach ($entry in @(
    @('MemoryInMB', [string]$MemoryMB), @('Networking', 'Enable'),
    @('ClipboardRedirection', 'Disable'), @('AudioInput', 'Disable'), @('VideoInput', 'Disable')
)) {
    $node = $xml.CreateElement($entry[0])
    $node.InnerText = $entry[1]
    $null = $config.AppendChild($node)
}
$mapped = $xml.CreateElement('MappedFolders')
$null = $config.AppendChild($mapped)
foreach ($entry in @(@($inputPath, 'C:\FSQInput', 'true'), @($outputPath, 'C:\FSQOutput', 'false'))) {
    $folder = $xml.CreateElement('MappedFolder')
    foreach ($pair in @(@('HostFolder', $entry[0]), @('SandboxFolder', $entry[1]), @('ReadOnly', $entry[2]))) {
        $node = $xml.CreateElement($pair[0])
        $node.InnerText = $pair[1]
        $null = $folder.AppendChild($node)
    }
    $null = $mapped.AppendChild($folder)
}
$logon = $xml.CreateElement('LogonCommand')
$command = $xml.CreateElement('Command')
$command.InnerText = 'powershell.exe -NoProfile -File C:\FSQInput\Initialize-FsqSandbox.ps1'
$null = $logon.AppendChild($command)
$null = $config.AppendChild($logon)
$configurationPath = Join-Path $runRoot 'sandbox.wsb'
$xml.Save($configurationPath)
if ($Launch) { Start-Process -FilePath $launcher.Source -ArgumentList ('"{0}"' -f $configurationPath) | Out-Null }
[pscustomobject]@{
    State = 'prepared'
    LaunchRequested = [bool]$Launch
    Configuration = $configurationPath
    InputDirectory = $inputPath
    OutputDirectory = $outputPath
    StatusFile = (Join-Path $outputPath 'status.json')
}
