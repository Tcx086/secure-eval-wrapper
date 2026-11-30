param(
  [Parameter(Mandatory=$true)][string]$Config,
  [Parameter(Mandatory=$true)][string]$RunId,
  [Parameter(Mandatory=$true)][string]$CanonicalCommit,
  [Parameter(Mandatory=$true)][string]$FormalStart,
  [Parameter(Mandatory=$true)][string]$FormalEnd,
  [Parameter(Mandatory=$true)][string]$StateRoot,
  [Parameter(Mandatory=$true)][string]$LandingRoot
)
$ErrorActionPreference = 'Stop'
$runtime = (Resolve-Path -LiteralPath (Split-Path -Parent $PSScriptRoot)).Path
$configPath = (Resolve-Path -LiteralPath $Config).Path
$statePath = [IO.Path]::GetFullPath($StateRoot)
$landingPath = [IO.Path]::GetFullPath($LandingRoot)
$settings = Get-Content -LiteralPath $configPath -Raw | ConvertFrom-Json
$node = (Resolve-Path -LiteralPath $settings.paths.node_path).Path
$tsx = (Resolve-Path -LiteralPath (Join-Path $runtime 'node_modules\tsx\dist\cli.mjs')).Path
$cli = (Resolve-Path -LiteralPath (Join-Path $runtime 'src\cli.ts')).Path
$contractPath = Join-Path $statePath 'contract.json'
if (-not (Test-Path -LiteralPath $contractPath)) { throw 'research run is not prepared' }
$contract = Get-Content -LiteralPath $contractPath -Raw | ConvertFrom-Json
$contractMatches = $contract.schema_version -eq 'research-run-contract-v1' -and $contract.run_id -eq $RunId -and
  $contract.config -eq $configPath -and $contract.config_identity -eq $settings.config_identity -and $contract.canonical_commit -eq $CanonicalCommit -and
  [DateTimeOffset]::Parse($contract.formal_start).ToUniversalTime() -eq [DateTimeOffset]::Parse($FormalStart).ToUniversalTime() -and
  [DateTimeOffset]::Parse($contract.formal_end).ToUniversalTime() -eq [DateTimeOffset]::Parse($FormalEnd).ToUniversalTime() -and
  $contract.state_root -eq $statePath -and $contract.landing_root -eq $landingPath
if (-not $contractMatches) { throw 'research run contract identity mismatch' }
$logRoot = Join-Path $statePath 'logs'
$recoveryRoot = Join-Path $statePath 'recovery'
$stdoutPath = Join-Path $logRoot 'stdout.log'
$stderrPath = Join-Path $logRoot 'stderr.log'
New-Item -ItemType Directory -Path $logRoot,$recoveryRoot -Force | Out-Null
$arguments = @('research-run','--config',$configPath,'--run-id',$RunId,'--canonical-commit',$CanonicalCommit,'--formal-start',$FormalStart,'--formal-end',$FormalEnd,'--state-root',$statePath,'--landing-root',$landingPath)
$maxRestarts = 3
$restartDelaySeconds = 60
$restartCount = 0
while ($true) {
  if (Test-Path -LiteralPath (Join-Path $statePath 'completed.json')) { exit 0 }
  if (Test-Path -LiteralPath (Join-Path $statePath 'fatal.json')) { exit 1 }
  $previousErrorActionPreference = $ErrorActionPreference
  try {
    $ErrorActionPreference = 'Continue'
    & $node $tsx $cli @arguments 1>> $stdoutPath 2>> $stderrPath
    $runtimeExitCode = $LASTEXITCODE
  } finally {
    $ErrorActionPreference = $previousErrorActionPreference
  }
  if ($runtimeExitCode -eq 0) { exit 0 }
  if (Test-Path -LiteralPath (Join-Path $statePath 'fatal.json')) { exit $runtimeExitCode }
  if ($restartCount -ge $maxRestarts) {
    $fatal = @{ schema_version = 'research-run-fatal-v1'; run_id = $RunId; fatal_at = [DateTimeOffset]::UtcNow.ToString('o'); errors = @('RECOVERY_EXHAUSTED') } | ConvertTo-Json -Compress
    Set-Content -LiteralPath (Join-Path $statePath 'fatal.json') -Value $fatal -Encoding utf8NoBOM
    exit $runtimeExitCode
  }
  $restartCount++
  $timestamp = [DateTimeOffset]::UtcNow.ToString('o')
  Add-Content -LiteralPath (Join-Path $recoveryRoot 'restart-events.log') -Value "RUNTIME_RESTART attempt=$restartCount previous_exit_code=$runtimeExitCode delay_seconds=$restartDelaySeconds timestamp=$timestamp"
  Start-Sleep -Seconds $restartDelaySeconds
}
