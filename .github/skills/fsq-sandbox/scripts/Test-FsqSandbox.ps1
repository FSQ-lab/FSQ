# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

[CmdletBinding()]
param()

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$hostScript = Join-Path $PSScriptRoot 'New-FsqSandbox.ps1'
$guestScript = Join-Path $PSScriptRoot 'Initialize-FsqSandbox.ps1'
$nativeScript = Join-Path $PSScriptRoot 'Invoke-FsqNativeProcess.ps1'
$featureScript = Join-Path $PSScriptRoot 'Enable-FsqSandbox.ps1'
$testRoot = Join-Path ([IO.Path]::GetTempPath()) ('fsq-sandbox-test-' + [Guid]::NewGuid().ToString('N'))

function Assert-True([bool]$Condition, [string]$Message) {
    if (-not $Condition) { throw $Message }
}

function Assert-Fails([scriptblock]$Operation, [string]$Pattern) {
    $failed = $false
    try { & $Operation | Out-Null } catch {
        if ($_.Exception.Message -notmatch $Pattern) { throw }
        $failed = $true
    }
    Assert-True $failed "Expected failure matching: $Pattern"
}

try {
    $null = New-Item -ItemType Directory -Path $testRoot
    $wheels = Join-Path $testRoot 'wheels'
    $null = New-Item -ItemType Directory -Path $wheels
    $installer = Join-Path $testRoot 'python.exe'
    [IO.File]::WriteAllText($installer, 'Synthetic fixture. Never execute.')
    [IO.File]::WriteAllText((Join-Path $wheels 'fsq_agent-1.0-py3-none-any.whl'), 'Synthetic FSQ wheel.')
    [IO.File]::WriteAllText((Join-Path $wheels 'dependency-1.0-py3-none-any.whl'), 'Synthetic dependency.')
    $approvedHash = (Get-FileHash -LiteralPath $installer -Algorithm SHA256).Hash
    $output = Join-Path $testRoot 'output & spaces'
    $goal = 'Open calculator ' + [char]0x8BA1 + [char]0x7B97 + [char]0x5668
    $parameters = @{
        PythonInstaller = $installer; PythonInstallerSha256 = $approvedHash
        WheelDirectory = $wheels; OutputRoot = $output; Goal = $goal
    }
    $first = & $hostScript @parameters
    $second = & $hostScript @parameters
    Assert-True ($first.State -eq 'prepared' -and -not $first.LaunchRequested) 'Preparation must not launch.'
    Assert-True ($first.Configuration -ne $second.Configuration) 'Recreation must use a new directory.'
    Assert-True (-not (Test-Path -LiteralPath $first.StatusFile)) 'Preparation must not claim guest readiness.'
    [xml]$xml = Get-Content -LiteralPath $first.Configuration -Raw
    $maps = @($xml.Configuration.MappedFolders.MappedFolder)
    Assert-True ($maps.Count -eq 2) 'Only two folders may be mapped.'
    Assert-True ($maps[0].HostFolder -eq $first.InputDirectory -and $maps[0].ReadOnly -eq 'true') 'Input must be correctly escaped and read-only.'
    Assert-True ($maps[1].HostFolder -eq $first.OutputDirectory -and $maps[1].ReadOnly -eq 'false') 'Only the dedicated output is writable.'
    Assert-True ($xml.Configuration.MemoryInMB -eq '8192') 'Default memory must be 8 GB.'
    Assert-True ($xml.Configuration.ClipboardRedirection -eq 'Disable') 'Clipboard sharing must be disabled.'
    Assert-True ($xml.Configuration.LogonCommand.Command -eq 'powershell.exe -NoProfile -File C:\FSQInput\Initialize-FsqSandbox.ps1') 'Guest startup command mismatch.'
    $manifest = Get-Content -LiteralPath (Join-Path $first.InputDirectory 'manifest.json') -Raw -Encoding UTF8 | ConvertFrom-Json
    Assert-True ($manifest.goal -eq $goal) 'Unicode goals must round-trip.'
    Assert-True ($manifest.files.Count -eq 5) 'Only installer, two wheels, and two guest scripts belong in the input.'
    foreach ($entry in $manifest.files) {
        $hash = (Get-FileHash -LiteralPath (Join-Path $first.InputDirectory $entry.path) -Algorithm SHA256).Hash
        Assert-True ($hash -eq $entry.sha256) 'All staged file hashes must match.'
    }
    $badHash = '0' * 64
    Assert-Fails { & $hostScript -PythonInstaller $installer -PythonInstallerSha256 $badHash -WheelDirectory $wheels -OutputRoot $output } 'SHA-256'
    $duplicate = Join-Path $wheels 'fsq_agent-2.0-py3-none-any.whl'
    [IO.File]::WriteAllText($duplicate, 'Ambiguous fixture.')
    Assert-Fails { & $hostScript @parameters } 'exactly one'
    Remove-Item -LiteralPath $duplicate
    Assert-Fails { & $hostScript -PythonInstaller $installer -PythonInstallerSha256 $approvedHash -WheelDirectory $wheels -OutputRoot 'relative-output' } 'absolute'
    Assert-Fails { & $guestScript } 'only from'
    . $nativeScript
    $fixture = Join-Path $testRoot 'native.ps1'
    [IO.File]::WriteAllText($fixture, 'param([string]$Value, [int]$Code = 0); [Console]::OutputEncoding = New-Object Text.UTF8Encoding($false); [Console]::Out.Write($Value); [Console]::Error.Write("warning"); exit $Code')
    $stdout = Join-Path $testRoot 'native-out.txt'
    $stderr = Join-Path $testRoot 'native-err.txt'
    $nativePowerShell = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
    $value = $goal + ' "quoted" path\'
    $nativeArguments = @('-NoProfile', '-File', $fixture, '-Value', $value)
    $code = Invoke-FsqNativeProcess -Executable $nativePowerShell -Arguments $nativeArguments -OutputPath $stdout -ErrorPath $stderr
    Assert-True ($code -eq 0) 'Native stderr must not turn a successful exit into failure.'
    Assert-True ([IO.File]::ReadAllText($stdout) -eq $value) 'Unicode, quotes, and trailing slashes must survive argument passing.'
    Assert-True ([IO.File]::ReadAllText($stderr) -eq 'warning') 'Native stderr must be collected separately.'
    $code = Invoke-FsqNativeProcess -Executable $nativePowerShell -Arguments ($nativeArguments + @('-Code', '7')) -OutputPath $stdout -ErrorPath $stderr
    Assert-True ($code -eq 7) 'Native failure exit codes must be preserved.'
    foreach ($script in @($hostScript, $guestScript, $nativeScript, $featureScript)) {
        $tokens = $null
        $errors = $null
        [void][Management.Automation.Language.Parser]::ParseFile($script, [ref]$tokens, [ref]$errors)
        Assert-True ($errors.Count -eq 0) 'Script must parse.'
    }
    $featureSource = Get-Content -LiteralPath $featureScript -Raw
    Assert-True ($featureSource -match 'Enable-WindowsOptionalFeature[^\r\n]+-NoRestart') 'Feature enable must explicitly forbid automatic reboot.'
    $principal = New-Object Security.Principal.WindowsPrincipal([Security.Principal.WindowsIdentity]::GetCurrent())
    if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
        Assert-Fails { & $featureScript -ResultPath (Join-Path $testRoot 'feature.json') } 'Administrator approval'
    }
    Write-Output 'PASS: preparation, independent recreations, XML escaping, shares, hashes, Unicode, invalid materials, guest host-guard, native stderr/exit codes/arguments, and script parsing. No installer or Sandbox was launched.'
} finally {
    if (Test-Path -LiteralPath $testRoot) { Remove-Item -LiteralPath $testRoot -Recurse -Force }
}
