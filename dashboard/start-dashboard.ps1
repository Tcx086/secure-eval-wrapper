param(
    [ValidateRange(1, 65535)]
    [int]$Port = 8787
)

& node (Join-Path $PSScriptRoot 'collector-server.mjs') --port $Port
