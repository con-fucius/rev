param([switch]$ExistingServices)
$ErrorActionPreference = 'Stop'
Set-Location (Join-Path $PSScriptRoot '../..')
if (-not (Test-Path -LiteralPath '.env')) { throw 'Copy .env.example (demo) or .env.services.example (existing services) to .env and fill its inputs.' }
$mode = if ($ExistingServices) { 'services' } else { 'demo' }
$env:REVENUE_LOCAL_STATE = "../../.local/$mode"
New-Item -ItemType Directory -Force -Path ".local/$mode" | Out-Null
New-Item -ItemType Directory -Force -Path '.local/trust' | Out-Null
$compose = @('compose', '--env-file', '.env', '-f', 'deploy/local/compose.yaml')
$services = @('app', 'gateway')
$build = @('app')
if ($ExistingServices) {
    New-Item -ItemType Directory -Force -Path '.local/approved-content' | Out-Null
    $compose += @('-f', 'deploy/local/services.yaml')
} else {
    $build += 'doris-mcp'
    $services += 'doris-mcp'
}
& docker @compose build @build
if ($LASTEXITCODE -ne 0) { throw 'Application or MCP image build failed.' }
& docker @compose run --rm --no-deps prepare
if ($LASTEXITCODE -ne 0) { throw 'Local configuration preparation failed.' }
& docker @compose stop @services
if ($LASTEXITCODE -ne 0) { throw 'Could not stop the previous app, gateway and MCP safely.' }
& docker @compose up --detach --wait --wait-timeout 360
if ($LASTEXITCODE -ne 0) { throw 'Startup failed. Service status: docker compose -f deploy/local/compose.yaml ps. Logs can contain protected service details; do not post them publicly.' }
& docker @compose run --rm --no-deps status
if ($LASTEXITCODE -ne 0) { throw 'The app is running but queries did not qualify. Open /admin to inspect the affected service.' }
Write-Output "Stop with docker $($compose -join ' ') stop; keep volumes and .local/$mode for saved work."
