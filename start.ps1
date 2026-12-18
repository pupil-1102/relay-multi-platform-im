# Relay one-command launcher (Windows PowerShell)
$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $root

function Assert-LastExit([string]$step) {
  if ($LASTEXITCODE -ne 0) {
    Write-Host "[Relay] $step failed (exit $LASTEXITCODE); refusing to continue." -ForegroundColor Red
    exit 1
  }
}

# HOST/PORT are read from the environment so a deployment can bind beyond
# loopback. Keeping the default is intentional for local development.
$hostName = if ($env:HOST) { $env:HOST } else { "127.0.0.1" }
$port = if ($env:PORT) { $env:PORT } else { "8000" }

if (-not (Test-Path ".venv\Scripts\python.exe")) {
  Write-Host "[Relay] creating virtual environment..." -ForegroundColor Cyan
  if (Get-Command py -ErrorAction SilentlyContinue) {
    py -3.13 -m venv .venv
    if ($LASTEXITCODE -ne 0) {
      python -m venv .venv
      Assert-LastExit "virtual environment (python fallback)"
    }
  } else {
    python -m venv .venv
    Assert-LastExit "virtual environment"
  }
}

# Probe without swallowing real import errors into a misleading pip retry.
& ".\.venv\Scripts\python.exe" -c "import fastapi, sqlalchemy"
if ($LASTEXITCODE -ne 0) {
  Write-Host "[Relay] installing backend dependencies..." -ForegroundColor Cyan
  & ".\.venv\Scripts\python.exe" -m pip install -r "backend\requirements-dev.txt"
  Assert-LastExit "pip install"
  & ".\.venv\Scripts\python.exe" -c "import fastapi, sqlalchemy"
  Assert-LastExit "backend dependency verification"
}

# Always rebuild: a stale dist would silently hide frontend changes.
Write-Host "[Relay] building frontend..." -ForegroundColor Cyan
npm --prefix frontend install --no-audit --no-fund
Assert-LastExit "npm install"
npm --prefix frontend run build
Assert-LastExit "npm run build"
if (-not (Test-Path "frontend\dist\index.html")) {
  Write-Host "[Relay] frontend build produced no dist/index.html." -ForegroundColor Red
  exit 1
}

if (-not (Test-Path ".env")) {
  Copy-Item ".env.example" ".env"
  Write-Host "[Relay] created .env from .env.example (demo mode)" -ForegroundColor DarkGray
}

Write-Host "[Relay] applying database migrations..." -ForegroundColor Cyan
& ".\.venv\Scripts\python.exe" -m backend.app.migrate
Assert-LastExit "database migration"

Write-Host ""
Write-Host "  Relay is starting at http://$hostName`:$port" -ForegroundColor Green
Write-Host "  Demo login: click '进入演示工作台'" -ForegroundColor DarkGray
Write-Host ""

# Only auto-open a browser when the server is reachable locally.
if ($hostName -in @("127.0.0.1", "localhost", "::1")) {
  Start-Job -ScriptBlock {
    param($p)
    Start-Sleep -Seconds 3
    Start-Process "http://127.0.0.1:$p"
  } -ArgumentList $port | Out-Null
}

& ".\.venv\Scripts\python.exe" -m uvicorn backend.app.main:app --host $hostName --port $port
