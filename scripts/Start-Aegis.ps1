# Windows entry point; services stay in WSL and credentials stay in local files.
param([switch]$NoBrowser, [ValidateRange(0, 86400)][int]$RunSeconds = 0)
$ErrorActionPreference = 'Stop'
$root = Split-Path $PSScriptRoot -Parent
$worker = $null
$run = $null
$exitCode = 1

function Invoke-Checked([string]$Program, [string[]]$Arguments) {
    & $Program @Arguments
    if ($LASTEXITCODE -ne 0) { throw "Command failed: $Program. Check the message above." }
}

try {
    Set-Location -LiteralPath $root
    $config = @{ distro = 'Ubuntu'; python = '.venv/bin/python'; binary = 'build/release/simulator/aegis-simulator' }
    $configPath = Join-Path $root '.local\windows-launcher.json'
    if (Test-Path -LiteralPath $configPath) {
        $saved = Get-Content -LiteralPath $configPath -Raw | ConvertFrom-Json
        foreach ($key in @('distro', 'python', 'binary')) {
            if ($saved.PSObject.Properties.Name -contains $key) { $config[$key] = $saved.$key }
        }
    }
    foreach ($value in $config.Values) {
        if ($value -isnot [string] -or $value -match '["\r\n]' -or -not $value.Trim() -or $value.StartsWith('-')) {
            throw 'Invalid launcher setting. Use plain distro names and Linux paths without quotes or newlines.'
        }
    }
    if ($config.distro -match '\s') { throw 'Use a WSL distribution name without spaces.' }
    $wsl = (Get-Command wsl.exe -ErrorAction Stop).Source
    $docker = Get-Command docker.exe -ErrorAction SilentlyContinue
    if (-not $docker) {
        $dockerPath = Join-Path $env:LOCALAPPDATA 'Programs\DockerDesktop\resources\bin\docker.exe'
        if (-not (Test-Path -LiteralPath $dockerPath)) { throw 'Install Docker Desktop and enable its WSL2 integration first.' }
    } else { $dockerPath = $docker.Source }
    foreach ($path in @('.env', '.env.commands', '.local/tls/cert.pem', '.local/tls/key.pem', 'dashboard/dist/index.html')) {
        if (-not (Test-Path -LiteralPath (Join-Path $root $path))) { throw "Missing $path. Complete README setup before launching." }
    }
    Write-Host 'Checking WSL and Docker Desktop...'
    Invoke-Checked $wsl @('-d', $config.distro, '--cd', $root, '--exec', $config.python, 'scripts/desktop_session.py', '--check', '--binary', $config.binary)
    $previousPreference = $ErrorActionPreference
    try {
        $ErrorActionPreference = 'Continue'
        & $dockerPath info --format '{{.ServerVersion}}' 2>$null | Out-Null
        $dockerCode = $LASTEXITCODE
    } finally { $ErrorActionPreference = $previousPreference }
    if ($dockerCode -ne 0) { throw 'Start Docker Desktop, wait until it is ready, then reopen AEGIS.' }
    Write-Host 'Starting the existing PostgreSQL service (its data is preserved)...'
    Invoke-Checked $dockerPath @('compose', '--env-file', '.env', '-f', 'infrastructure/compose.yaml', 'up', '-d', '--wait', '--wait-timeout', '60', 'postgres')
    & $wsl -d $config.distro --cd $root --exec $config.python scripts/desktop_session.py --check-database --binary $config.binary
    if ($LASTEXITCODE -eq 3) {
        if ($NoBrowser) { throw 'Create an administrator using the README before an unattended launch.' }
        $username = Read-Host 'First launch: choose your administrator username (lowercase, 3-32 characters)'
        Invoke-Checked $wsl @('-d', $config.distro, '--cd', $root, '--exec', $config.python, '-m', 'aegis_ground', '--init-admin', '--username', $username, '--env-file', '.env.commands')
    } elseif ($LASTEXITCODE -ne 0) { throw 'Database setup is incomplete. Follow the README migration steps.' }
    $relativeRun = '.local/launcher/' + [guid]::NewGuid().ToString('N')
    $run = Join-Path $root $relativeRun
    New-Item -ItemType Directory -Path $run -Force | Out-Null
    Set-Content -LiteralPath (Join-Path $run 'heartbeat') -Value 'alive'
    # Windows PowerShell uses a single argument string; all interpolated values
    # are validated above and paths with spaces are quoted individually.
    # WSL treats quotes around -d literally; keep the validated distro unquoted.
    $wslRoot = $root.Replace('\', '/')
    $arguments = '-d {0} --cd "{1}" --exec "{2}" scripts/desktop_session.py --binary "{3}" --run-dir "{4}"' -f $config.distro, $wslRoot, $config.python, $config.binary, $relativeRun
    $worker = Start-Process -FilePath $wsl -ArgumentList $arguments -PassThru -WindowStyle Hidden -RedirectStandardOutput (Join-Path $run 'session.log') -RedirectStandardError (Join-Path $run 'session-error.log')
    Write-Host "Starting collector, API and simulator. Logs: $run"
    Write-Host 'Keep this window open. Press Q to stop AEGIS cleanly.'
    $started = Get-Date
    $opened = $false
    $cancelled = $false
    while (-not $worker.HasExited) {
        Set-Content -LiteralPath (Join-Path $run 'heartbeat') -Value 'alive'
        $ready = Join-Path $run 'ready.json'
        if (-not $opened -and (Test-Path -LiteralPath $ready)) {
            $url = (Get-Content -LiteralPath $ready -Raw | ConvertFrom-Json).url
            $address = [uri]$url
            if ($address.Scheme -ne 'https' -or -not [Net.IPAddress]::IsLoopback([Net.IPAddress]::Parse($address.DnsSafeHost)) -or $address.UserInfo -or $address.Query -or $address.Fragment) { throw 'Invalid local dashboard address.' }
            Write-Host "AEGIS is ready: $url"
            if (-not $NoBrowser) { Start-Process $url }
            $opened = $true
        }
        if ($RunSeconds -gt 0 -and ((Get-Date) - $started).TotalSeconds -ge $RunSeconds) { break }
        if (-not [Console]::IsInputRedirected -and [Console]::KeyAvailable -and [Console]::ReadKey($true).Key -eq 'Q') { $cancelled = $true; break }
        Start-Sleep -Milliseconds 500
        $worker.Refresh()
    }
    if ($worker.HasExited) {
        $worker.WaitForExit()
        if ($worker.ExitCode -ne 0) {
            Get-Content -LiteralPath (Join-Path $run 'session-error.log') -ErrorAction SilentlyContinue
            throw "AEGIS stopped unexpectedly. See logs in $run"
        }
    }
    if (-not $opened -and -not $cancelled) { throw 'AEGIS stopped before startup completed. See the session logs.' }
    $exitCode = 0
} catch {
    Write-Host "AEGIS: $($_.Exception.Message)" -ForegroundColor Red
} finally {
    if ($run) { Set-Content -LiteralPath (Join-Path $run 'stop') -Value 'stop' }
    if ($worker -and -not $worker.HasExited) {
        if (-not $worker.WaitForExit(20000)) {
            Write-Warning 'Shutdown is taking longer than expected. The WSL watchdog will stop owned services when this window closes.'
        }
    }
    Write-Host 'Launcher closed. PostgreSQL and Docker are left running; no data or accounts were removed.'
}
exit $exitCode
