param(
    [Parameter(Mandatory=$true)][string]$OutputPath,
    [int]$Seconds = 2700,
    [string]$DockerPath = "$env:LOCALAPPDATA\Programs\DockerDesktop\resources\bin\docker.exe"
)
$ErrorActionPreference = 'Stop'
if ($Seconds -lt 1 -or $Seconds -gt 7200) { throw 'Invalid sampler duration' }
if (Test-Path -LiteralPath $OutputPath) { throw 'Sampler output already exists' }
$stream = [System.IO.StreamWriter]::new($OutputPath, $false, [System.Text.UTF8Encoding]::new($false))
$clock = [System.Diagnostics.Stopwatch]::StartNew()
try {
    while ($clock.Elapsed.TotalSeconds -lt $Seconds -and -not (Test-Path -LiteralPath ($OutputPath + '.stop'))) {
        $info = [System.Diagnostics.ProcessStartInfo]::new()
        $info.FileName = $DockerPath
        $info.Arguments = 'stats --no-stream --format "{{json .}}" aegis-postgres-1'
        $info.UseShellExecute = $false
        $info.CreateNoWindow = $true
        $info.RedirectStandardOutput = $true
        $info.RedirectStandardError = $true
        $child = [System.Diagnostics.Process]::Start($info)
        try {
            $stdout = $child.StandardOutput.ReadToEndAsync()
            $stderr = $child.StandardError.ReadToEndAsync()
            if (-not $child.WaitForExit(6000)) {
                $child.Kill()
                $child.WaitForExit()
                throw 'Database sampler child timed out'
            }
            if ($child.ExitCode -ne 0) { throw 'Database sampler child failed' }
            $value = $stdout.GetAwaiter().GetResult() | ConvertFrom-Json
            $entry = [ordered]@{
                sampled_utc = [DateTime]::UtcNow.ToString('o')
                monotonic_seconds = $clock.Elapsed.TotalSeconds
                MemUsage = $value.MemUsage
                CPUPerc = $value.CPUPerc
                PIDs = $value.PIDs
                BlockIO = $value.BlockIO
            }
            $stream.WriteLine(($entry | ConvertTo-Json -Compress))
            $stream.Flush()
        } catch {
            $stream.WriteLine((@{ sampled_utc = [DateTime]::UtcNow.ToString('o'); error = 'database_probe_failed' } | ConvertTo-Json -Compress))
            $stream.Flush()
        } finally { $child.Dispose() }
        Start-Sleep -Seconds 3
    }
} finally { $stream.Dispose() }
