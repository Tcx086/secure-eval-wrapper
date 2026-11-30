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
$launcher = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot 'start-research-run.ps1')).Path
$configPath = (Resolve-Path -LiteralPath $Config).Path
$statePath = [IO.Path]::GetFullPath($StateRoot)
$landingPath = [IO.Path]::GetFullPath($LandingRoot)
$settings = Get-Content -LiteralPath $configPath -Raw | ConvertFrom-Json
$node = (Resolve-Path -LiteralPath $settings.paths.node_path).Path
$tsx = (Resolve-Path -LiteralPath (Join-Path $runtime 'node_modules\tsx\dist\cli.mjs')).Path
$cli = (Resolve-Path -LiteralPath (Join-Path $runtime 'src\cli.ts')).Path
$arguments = @('prepare-research-run','--config',$configPath,'--run-id',$RunId,'--canonical-commit',$CanonicalCommit,'--formal-start',$FormalStart,'--formal-end',$FormalEnd,'--state-root',$statePath,'--landing-root',$landingPath)
$validationJson = & $node $tsx $cli @arguments
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
$validation = $validationJson | ConvertFrom-Json
function Quote-PowerShellLiteral([string]$Value) { return "'" + $Value.Replace("'", "''") + "'" }
$launchCommand = "& $(Quote-PowerShellLiteral $launcher) -Config $(Quote-PowerShellLiteral $configPath) -RunId $(Quote-PowerShellLiteral $RunId) -CanonicalCommit $(Quote-PowerShellLiteral $CanonicalCommit) -FormalStart $(Quote-PowerShellLiteral $FormalStart) -FormalEnd $(Quote-PowerShellLiteral $FormalEnd) -StateRoot $(Quote-PowerShellLiteral $statePath) -LandingRoot $(Quote-PowerShellLiteral $landingPath)"
[pscustomobject]@{ prepared = $true; contract_path = (Join-Path $statePath 'contract.json'); config_identity = $validation.contract.config_identity; disk_free_bytes = $validation.disk_free_bytes; launch_command = $launchCommand; resume_command = $launchCommand } | ConvertTo-Json -Compress
