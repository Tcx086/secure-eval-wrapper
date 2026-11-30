param([Parameter(Mandatory=$true)][string]$ProcessIdentityPath)
$ErrorActionPreference = 'Stop'
$identity = Get-Content -Raw -LiteralPath (Resolve-Path -LiteralPath $ProcessIdentityPath) | ConvertFrom-Json
$ownedPid = [int]$identity.owned_pid
if ($ownedPid -le 0 -or $identity.owned_pid -ne $ownedPid -or
    -not $identity.process_start_time_utc -or -not $identity.executable_path -or
    -not [IO.Path]::IsPathFullyQualified([string]$identity.executable_path)) { throw 'REFUSE: incomplete process identity' }
$expectedStart = ([DateTimeOffset]$identity.process_start_time_utc).UtcDateTime
$process = Get-Process -Id $ownedPid -ErrorAction SilentlyContinue
if ($process) {
  # Retain this process object/handle through comparison and stop; never re-resolve the PID.
  $null = $process.Handle
  if ($process.StartTime.ToUniversalTime() -ne $expectedStart -or
      -not [string]::Equals($process.Path, $identity.executable_path, [StringComparison]::OrdinalIgnoreCase)) {
    throw 'REFUSE: live process creation identity or executable does not match'
  }
  Stop-Process -InputObject $process
}
[pscustomobject]@{ owned_pid = $ownedPid; stop_requested_at = [DateTimeOffset]::UtcNow.ToString('o'); global_process_kill_used = $false }
