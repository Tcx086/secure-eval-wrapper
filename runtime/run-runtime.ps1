param(
  [Parameter(Mandatory=$true)][string]$Config,
  [int]$DurationMs = 600000
)
$node = (Get-Command node -ErrorAction Stop).Source
$tsx = Join-Path $PSScriptRoot 'node_modules\tsx\dist\cli.mjs'
& $node $tsx (Join-Path $PSScriptRoot 'src\cli.ts') foreground --config $Config --duration-ms $DurationMs
exit $LASTEXITCODE
