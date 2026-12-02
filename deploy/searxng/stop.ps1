$ErrorActionPreference = 'Stop'

$root = $PSScriptRoot
$envFile = Join-Path $root '.env'
$composeFile = Join-Path $root 'docker-compose.yml'

if (-not (Test-Path -LiteralPath $envFile)) {
    Write-Host 'SearXNG has not been configured on this computer.'
    exit 0
}

$containerCli = Get-Command docker -ErrorAction SilentlyContinue
if (-not $containerCli) {
    $containerCli = Get-Command podman -ErrorAction SilentlyContinue
}
if (-not $containerCli) {
    throw 'Docker or Podman with Compose support is not installed or is not in PATH.'
}
$containerCommand = $containerCli.Source

Push-Location $root
try {
    & $containerCommand compose --env-file $envFile -f $composeFile down
    if ($LASTEXITCODE -ne 0) {
        throw 'SearXNG could not be stopped.'
    }
}
finally {
    Pop-Location
}

Write-Host 'SearXNG stopped. Its data volume is preserved.'
