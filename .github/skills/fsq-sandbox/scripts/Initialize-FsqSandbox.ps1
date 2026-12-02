# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

[CmdletBinding()]
param([switch]$ResumeGoal)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$inputRoot = 'C:\FSQInput'
$outputRoot = 'C:\FSQOutput'
$python = 'C:\FSQ\Python\python.exe'
$venvPython = 'C:\FSQ\venv\Scripts\python.exe'
$stage = 'verify_materials'
$utf8 = New-Object Text.UTF8Encoding($false)
$environmentMarker = 'C:\FSQ\environment-ready'
$env:PYTHONIOENCODING = 'utf-8'
[Console]::OutputEncoding = $utf8
$OutputEncoding = $utf8

function Write-Status([string]$State, [string]$Message, $ExitCode = $null) {
    $status = [ordered]@{
        state = $State; stage = $script:stage; message = $Message
        updated_at = [DateTime]::UtcNow.ToString('o'); exit_code = $ExitCode
    } | ConvertTo-Json
    $temporary = Join-Path $outputRoot ('status-' + [Guid]::NewGuid().ToString('N') + '.tmp')
    [IO.File]::WriteAllText($temporary, $status, $utf8)
    Move-Item -LiteralPath $temporary -Destination (Join-Path $outputRoot 'status.json') -Force
}

function Invoke-Python([string]$Executable, [string[]]$Arguments) {
    $code = Invoke-FsqNativeProcess -Executable $Executable -Arguments $Arguments `
        -OutputPath (Join-Path $outputRoot 'initialize.log') -ErrorPath (Join-Path $outputRoot 'initialize-stderr.log') -Append
    if ($code -ne 0) { throw "Python preparation command failed with exit code $code. See initialize.log and initialize-stderr.log." }
}

if ($PSScriptRoot -ne $inputRoot -or -not (Test-Path -LiteralPath $outputRoot -PathType Container)) {
    throw 'Run this script only from C:\FSQInput inside the prepared Windows Sandbox with C:\FSQOutput mapped.'
}
$lock = $null
try {
    $lock = [IO.File]::Open((Join-Path $outputRoot 'initializer.lock'), [IO.FileMode]::OpenOrCreate, [IO.FileAccess]::ReadWrite, [IO.FileShare]::None)
} catch {
    throw 'Cannot acquire the guest initializer lock. Another initializer may be running or the output share may be unavailable.'
}
if (Test-Path -LiteralPath (Join-Path $outputRoot 'goal-submitted.json')) {
    $lock.Dispose()
    throw 'This goal has already been submitted. Inspect its existing results; do not rerun an unknown, failed, or completed execution.'
}
try {
    Write-Status 'initializing' 'Verifying the frozen installation materials.'
    $manifest = Get-Content -LiteralPath (Join-Path $inputRoot 'manifest.json') -Raw -Encoding UTF8 | ConvertFrom-Json
    if ($manifest.schema -ne 1) { throw 'Unsupported Sandbox material manifest.' }
    foreach ($entry in $manifest.files) {
        $candidate = [IO.Path]::GetFullPath((Join-Path $inputRoot $entry.path))
        if (-not $candidate.StartsWith($inputRoot + '\', [StringComparison]::OrdinalIgnoreCase)) { throw 'Manifest path escapes the input directory.' }
        if ((Get-FileHash -LiteralPath $candidate -Algorithm SHA256).Hash -ne $entry.sha256) { throw 'A staged material hash does not match.' }
    }
    . (Join-Path $inputRoot 'Invoke-FsqNativeProcess.ps1')
    if (-not $ResumeGoal) {
        $stage = 'install_python'
        Write-Status 'initializing' 'Installing Python from the verified offline installer.'
        $installer = Start-Process -FilePath (Join-Path $inputRoot 'python-installer.exe') -Wait -PassThru -ArgumentList @(
            '/quiet', '/norestart', 'InstallAllUsers=0', 'TargetDir=C:\FSQ\Python',
            'Include_launcher=0', 'Include_test=0', 'PrependPath=0', 'Shortcuts=0',
            '/log', 'C:\FSQOutput\python-install.log'
        )
        if ($installer.ExitCode -ne 0) { throw "Python installer returned $($installer.ExitCode). A reboot or manual intervention may be required; no automatic reboot is performed." }
        $stage = 'install_fsq'
        Write-Status 'initializing' 'Installing FSQ and dependencies from the offline wheelhouse.'
        Invoke-Python $python @('-m', 'venv', 'C:\FSQ\venv')
        $wheel = Join-Path (Join-Path $inputRoot 'wheels') $manifest.fsq_wheel
        if ([IO.Path]::GetFileName($manifest.fsq_wheel) -ne $manifest.fsq_wheel) { throw 'Invalid FSQ wheel filename.' }
        Invoke-Python $venvPython @('-m', 'pip', '--isolated', 'install', '--no-index', '--find-links', 'C:\FSQInput\wheels', $wheel)
        Invoke-Python $venvPython @('-m', 'pip', '--isolated', 'check')
        Invoke-Python $venvPython @('-c', 'import sys; assert sys.version_info >= (3, 11); import fsq_agent, pywinauto, PIL')
        Invoke-Python $venvPython @('-m', 'fsq_agent.cli', '--help')
        [IO.File]::WriteAllText($environmentMarker, 'Initialization checks passed.', $utf8)
    } elseif (-not (Test-Path -LiteralPath $venvPython -PathType Leaf) -or -not (Test-Path -LiteralPath $environmentMarker -PathType Leaf)) {
        throw 'Initialization has not completed. ResumeGoal cannot install or repair the environment.'
    }
    $stage = 'environment_ready'
    if ([string]::IsNullOrWhiteSpace($manifest.goal)) {
        Write-Status 'environment_ready' 'Python and FSQ are installed. No GUI test was requested; Provider, application, and desktop behavior remain unverified.'
        return
    }
    $stage = 'provider'
    $providerExit = Invoke-FsqNativeProcess -Executable $venvPython `
        -Arguments @('-m', 'fsq_agent.cli', '--output', 'json', 'providers', 'status') `
        -OutputPath (Join-Path $outputRoot 'provider-status.json') -ErrorPath (Join-Path $outputRoot 'provider-error.log')
    if ($providerExit -ne 0) {
        Write-Status 'awaiting_provider' 'Configure the Provider privately inside Sandbox, then run C:\FSQInput\Initialize-FsqSandbox.ps1 -ResumeGoal. Provider status is not a connection test.'
        return
    }
    $stage = 'execute_goal'
    $submitted = [ordered]@{ submitted_at = [DateTime]::UtcNow.ToString('o') } | ConvertTo-Json
    [IO.File]::WriteAllText((Join-Path $outputRoot 'goal-submitted.json'), $submitted, $utf8)
    Write-Status 'running' 'Executing the single authorized Windows Quick Test goal.'
    $runExit = Invoke-FsqNativeProcess -Executable $venvPython `
        -Arguments @('-m', 'fsq_agent.cli', '--output', 'jsonl', '--non-interactive', 'quick-test', 'run', '--platform', 'windows', '--goal', $manifest.goal) `
        -OutputPath (Join-Path $outputRoot 'fsq-events.jsonl') -ErrorPath (Join-Path $outputRoot 'fsq-stderr.log')
    $stage = 'export_results'
    Write-Status 'running' 'FSQ ended; copying persisted Quick Test workspace evidence.' $runExit
    $workspace = Join-Path $env:USERPROFILE '.fsq\quick-test'
    if (Test-Path -LiteralPath $workspace -PathType Container) {
        Copy-Item -LiteralPath $workspace -Destination (Join-Path $outputRoot 'quick-test-workspace') -Recurse
    }
    $stage = 'finished'
    Write-Status 'completed' 'FSQ ended. Read its exit code and result evidence; completion does not mean the test passed.' $runExit
} catch {
    Write-Status 'failed' $_.Exception.Message
    throw
} finally {
    $lock.Dispose()
}
