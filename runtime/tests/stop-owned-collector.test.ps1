$ErrorActionPreference = 'Stop'
$global:waveBTestStops = 0
function Get-Process { param($Id, $ErrorAction) $global:waveBTestLive }
function Stop-Process { param($Id, $InputObject) $global:waveBTestStops++ }
$fixture = Join-Path ([IO.Path]::GetTempPath()) ('wave-b-pid-' + [guid]::NewGuid() + '.json')
@{ owned_pid = 123; process_start_time_utc = '2026-09-10T01:00:00Z'; executable_path = 'C:\node.exe' } | ConvertTo-Json | Set-Content -LiteralPath $fixture
try {
  $global:waveBTestLive = [pscustomobject]@{ Id = 123; StartTime = [datetime]'2026-09-10T02:00:00Z'; Path = 'C:\node.exe' }
  $refused = $false
  try { & "$PSScriptRoot/../operations/stop-owned-collector.ps1" -ProcessIdentityPath $fixture } catch { $refused = $true }
  if (-not $refused -or $global:waveBTestStops -ne 0) { throw 'P1-08 stale PID identity authorized termination of a replacement process' }
  foreach ($case in @('match', 'wrong-executable', 'missing-pid', 'missing-start', 'missing-path', 'malformed')) {
    $global:waveBTestStops = 0
    $global:waveBTestLive = if ($case -eq 'missing-pid') { $null } else { [pscustomobject]@{ Id = 123; StartTime = [datetime]'2026-09-10T01:00:00Z'; Path = if ($case -eq 'wrong-executable') { 'C:\unrelated.exe' } else { 'C:\node.exe' } } }
    $record = @{ owned_pid = 123; process_start_time_utc = '2026-09-10T01:00:00Z'; executable_path = 'C:\node.exe' }
    if ($case -eq 'missing-start') { $record.Remove('process_start_time_utc') }
    if ($case -eq 'missing-path') { $record.Remove('executable_path') }
    $record | ConvertTo-Json | Set-Content -LiteralPath $fixture
    if ($case -eq 'malformed') { Set-Content -LiteralPath $fixture -Value '{' }
    $refused = $false
    try { & "$PSScriptRoot/../operations/stop-owned-collector.ps1" -ProcessIdentityPath $fixture | Out-Null } catch { $refused = $true }
    $expectedRefusal = $case -notin @('match', 'missing-pid')
    $expectedStops = if ($case -eq 'match') { 1 } else { 0 }
    if ($refused -ne $expectedRefusal -or $global:waveBTestStops -ne $expectedStops) { throw "identity matrix failed: $case refused=$refused stops=$global:waveBTestStops error=$($Error[0])" }
  }
  'PID reuse refused; no real process discovery or termination used.'
} finally { Remove-Item -LiteralPath $fixture; Remove-Variable waveBTestStops,waveBTestLive -Scope Global }
