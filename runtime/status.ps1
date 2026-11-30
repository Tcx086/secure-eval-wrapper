param([string]$StateRoot = 'E:\microstructure\runtime-state')
$currentPath = Join-Path $StateRoot 'current-run.json'
$healthPath = Join-Path $StateRoot 'health.json'
$current = if (Test-Path -LiteralPath $currentPath) { Get-Content -LiteralPath $currentPath -Raw | ConvertFrom-Json } else { $null }
$health = if (Test-Path -LiteralPath $healthPath) { Get-Content -LiteralPath $healthPath -Raw | ConvertFrom-Json } else { $null }
[pscustomobject]@{
  captured_at = [DateTimeOffset]::UtcNow.ToString('o')
  current_run = $current
  health = $health
}
