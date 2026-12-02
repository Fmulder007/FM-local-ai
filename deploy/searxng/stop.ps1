$ErrorActionPreference = 'Stop'

$root = $PSScriptRoot
$envFile = Join-Path $root '.env'
$composeFile = Join-Path $root 'docker-compose.yml'

if (-not (Test-Path -LiteralPath $envFile)) {
    Write-Host 'SearXNG has not been configured on this computer.'
    exit 0
}
if (-not (Get-Command docker -ErrorAction SilentlyContinue)) {
    throw 'Docker is not installed or is not in PATH.'
}

Push-Location $root
try {
    & docker compose --env-file $envFile -f $composeFile down
    if ($LASTEXITCODE -ne 0) {
        throw 'SearXNG could not be stopped.'
    }
}
finally {
    Pop-Location
}

Write-Host 'SearXNG stopped. Its data volume is preserved.'
