$ErrorActionPreference = 'Stop'

$root = $PSScriptRoot
$envFile = Join-Path $root '.env'
$composeFile = Join-Path $root 'docker-compose.yml'

if (-not (Get-Command docker -ErrorAction SilentlyContinue)) {
    throw 'Docker is not installed or is not in PATH. Install and start Docker Desktop first.'
}

if (-not (Test-Path -LiteralPath $envFile)) {
    $bytes = New-Object byte[] 32
    $rng = [System.Security.Cryptography.RandomNumberGenerator]::Create()
    try {
        $rng.GetBytes($bytes)
    }
    finally {
        $rng.Dispose()
    }
    $secret = -join ($bytes | ForEach-Object { $_.ToString('x2') })
    @(
        'SEARXNG_VERSION=latest'
        'SEARXNG_HOST=127.0.0.1'
        'SEARXNG_PORT=8080'
        'SEARXNG_BIND_ADDRESS=0.0.0.0'
        "SEARXNG_SECRET=$secret"
    ) | Set-Content -LiteralPath $envFile -Encoding ASCII
}

Push-Location $root
try {
    & docker compose --env-file $envFile -f $composeFile up -d
    if ($LASTEXITCODE -ne 0) {
        throw 'SearXNG could not be started. Check that Docker Desktop is running.'
    }
}
finally {
    Pop-Location
}

Write-Host ''
Write-Host 'SearXNG is starting at http://127.0.0.1:8080'
Write-Host 'Keep Docker Desktop running while you use web search in LocalAI.'
