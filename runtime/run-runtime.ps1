param(
  [string]$Config = "$PSScriptRoot\config\research-first-capture-v2.json",
  [int]$DurationMs = 600000
)
$node = 'E:\microstructure\.toolchains\node22\node-v22.23.2-win-x64\node.exe'
$tsx = Join-Path $PSScriptRoot 'node_modules\tsx\dist\cli.mjs'
& $node $tsx (Join-Path $PSScriptRoot 'src\cli.ts') foreground --config $Config --duration-ms $DurationMs
exit $LASTEXITCODE
