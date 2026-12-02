# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

function Invoke-FsqNativeProcess {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory = $true)][string]$Executable,
        [string[]]$Arguments = @(),
        [Parameter(Mandatory = $true)][string]$OutputPath,
        [Parameter(Mandatory = $true)][string]$ErrorPath,
        [switch]$Append
    )

    $quoted = @(
        foreach ($argument in $Arguments) {
            $escaped = [regex]::Replace($argument, '(\\*)"', {
                param($match)
                ('\' * ($match.Groups[1].Value.Length * 2 + 1)) + '"'
            })
            $escaped = [regex]::Replace($escaped, '(\\+)$', {
                param($match)
                '\' * ($match.Value.Length * 2)
            })
            '"' + $escaped + '"'
        }
    )
    $info = New-Object Diagnostics.ProcessStartInfo
    $info.FileName = $Executable
    $info.Arguments = $quoted -join ' '
    $info.UseShellExecute = $false
    $info.CreateNoWindow = $true
    $info.RedirectStandardOutput = $true
    $info.RedirectStandardError = $true
    $process = New-Object Diagnostics.Process
    $process.StartInfo = $info
    $mode = [IO.FileMode]::Create
    if ($Append) { $mode = [IO.FileMode]::Append }
    $stdout = $null
    $stderr = $null
    try {
        $stdout = [IO.File]::Open($OutputPath, $mode, [IO.FileAccess]::Write, [IO.FileShare]::Read)
        $stderr = [IO.File]::Open($ErrorPath, $mode, [IO.FileAccess]::Write, [IO.FileShare]::Read)
        if (-not $process.Start()) { throw "Cannot start native executable: $Executable" }
        $outCopy = $process.StandardOutput.BaseStream.CopyToAsync($stdout)
        $errCopy = $process.StandardError.BaseStream.CopyToAsync($stderr)
        $process.WaitForExit()
        [void]$outCopy.GetAwaiter().GetResult()
        [void]$errCopy.GetAwaiter().GetResult()
        return $process.ExitCode
    } finally {
        if ($stdout) { $stdout.Dispose() }
        if ($stderr) { $stderr.Dispose() }
        $process.Dispose()
    }
}
