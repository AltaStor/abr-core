# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Norvitex OU (AltaStor.com)

$hostProcess = [int]$AbrArgs.host_process
$paths = @($AbrArgs.paths | ? { $_ } | % { ([string]$_).ToLowerInvariant() })
$stopped = @()
foreach ($process in @(Get-CimInstance Win32_Process -Filter "Name='abr-vhdx-tool.exe'")) {
    $line = ([string]$process.CommandLine).ToLowerInvariant()
    $wanted = if ($hostProcess) { $process.ParentProcessId -eq $hostProcess } else { $paths | ? { $line.Contains($_) } }
    if (-not $wanted) { continue }
    try {
        Stop-Process -Id $process.ProcessId -Force -ErrorAction Stop
        Wait-Process -Id $process.ProcessId -Timeout 30 -ErrorAction SilentlyContinue
        $stopped += "abr-vhdx-tool (process $($process.ProcessId), started $($process.CreationDate.ToString('s')))"
    } catch {
        if (Get-Process -Id $process.ProcessId -ErrorAction SilentlyContinue) { throw }
    }
}
[pscustomobject]@{ stopped = $stopped }
