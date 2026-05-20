param(
 [Parameter(Mandatory=$true)][string]$OutputPath,
 [string]$Distribution='Ubuntu',
 [string]$PythonPath='/tmp/aegis-python-check/bin/python',
 [ValidateRange(60,120)][int]$IntervalSeconds=60
)
$ErrorActionPreference='Stop'
if(Test-Path -LiteralPath $OutputPath){throw 'Qualification output already exists'}
if(-not ('AegisQualificationClock' -as [type])) {
 Add-Type -TypeDefinition @'
using System.Runtime.InteropServices;
public static class AegisQualificationClock {
 [DllImport("kernel32.dll")] public static extern bool QueryUnbiasedInterruptTime(out ulong value);
 [DllImport("kernel32.dll")] public static extern ulong GetTickCount64();
}
'@
}
$scriptPath=(& wsl.exe --distribution $Distribution --exec wslpath -u (Join-Path $PSScriptRoot 'probe_guest_clocks.py')).Trim()
if($LASTEXITCODE -ne 0){throw 'Guest path conversion failed'}
$info=[Diagnostics.ProcessStartInfo]::new()
$info.FileName='wsl.exe';$info.UseShellExecute=$false;$info.CreateNoWindow=$true
$info.RedirectStandardOutput=$true;$info.RedirectStandardError=$true
foreach($argument in @('--distribution',$Distribution,'--exec',$PythonPath,$scriptPath,'--interval-seconds',"$IntervalSeconds")){$info.ArgumentList.Add($argument)}
$process=[Diagnostics.Process]::Start($info)
$errors=$process.StandardError.ReadToEndAsync()
$watch=[Diagnostics.Stopwatch]::StartNew()
$writer=[IO.StreamWriter]::new($OutputPath,$false,[Text.UTF8Encoding]::new($false))
try {
 for($index=0;$index -lt 19;$index++){
  $read=$process.StandardOutput.ReadLineAsync()
  if(-not $read.Wait([int](($IntervalSeconds/6+10)*1000))){throw 'Guest sample timeout'}
  $line=$read.GetAwaiter().GetResult()
  if($null -eq $line -or $line.Length -gt 4096){throw 'Invalid guest sample'}
  [ulong]$interrupt=0
  if(-not [AegisQualificationClock]::QueryUnbiasedInterruptTime([ref]$interrupt)){throw 'Host clock unavailable'}
  $entry=@{host_stopwatch=$watch.Elapsed.TotalSeconds;host_interrupt=$interrupt/10000000.0;host_tick=[AegisQualificationClock]::GetTickCount64()/1000.0;host_utc=[DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds()/1000.0;guest=($line|ConvertFrom-Json)}
  $writer.WriteLine(($entry|ConvertTo-Json -Depth 4 -Compress));$writer.Flush()
 }
 if(-not $process.WaitForExit(5000) -or $process.ExitCode -ne 0){throw 'Guest probe failed'}
}finally{
 if(-not $process.HasExited){$process.Kill();$process.WaitForExit()}
 $writer.Dispose();$process.Dispose()
}
