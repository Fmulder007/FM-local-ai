$ErrorActionPreference = 'Stop'

$root = $PSScriptRoot
$envFile = Join-Path $root '.env'
$composeFile = Join-Path $root 'docker-compose.yml'

$containerCli = Get-Command docker -ErrorAction SilentlyContinue
if (-not $containerCli) {
    $containerCli = Get-Command podman -ErrorAction SilentlyContinue
}
if (-not $containerCli) {
    throw 'Docker or Podman with Compose support is not installed or is not in PATH.'
}
$containerCommand = $containerCli.Source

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
        'SEARXNG_PORT=38765'
        "SEARXNG_SECRET=$secret"
    ) | Set-Content -LiteralPath $envFile -Encoding ASCII
}
else {
    # Migrate the previous default without overwriting a user-selected custom port.
    $envLines = @(Get-Content -LiteralPath $envFile)
    $envUpdated = $false
    for ($i = 0; $i -lt $envLines.Count; $i++) {
        if ($envLines[$i] -eq 'SEARXNG_PORT=8080') {
            $envLines[$i] = 'SEARXNG_PORT=38765'
            $envUpdated = $true
        }
    }
    if ($envUpdated) {
        Set-Content -LiteralPath $envFile -Value $envLines -Encoding ASCII
    }
}

Push-Location $root
try {
    & $containerCommand compose --env-file $envFile -f $composeFile up -d
    if ($LASTEXITCODE -ne 0) {
        throw 'SearXNG could not be started. Check that Docker Desktop or Podman is running and Compose is available.'
    }
}
finally {
    Pop-Location
}

Write-Host ''
Write-Host 'SearXNG is starting at http://127.0.0.1:38765'
Write-Host 'Keep the container engine running while you use web search in LocalAI.'
