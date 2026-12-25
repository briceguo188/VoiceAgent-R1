[CmdletBinding()]
param(
    [int]$Port = 0,
    [string]$ModelDir = '',
    [string]$Quant = ''
)
$ErrorActionPreference = 'Stop'

$Root = $PSScriptRoot
$Base = Split-Path -Parent $Root

if ($Port -le 0) {
    if ($env:DESKTOP_ASR_PORT) {
        $Port = [int]$env:DESKTOP_ASR_PORT
    } elseif ($env:QWEN3_ASR_PORT) {
        $Port = [int]$env:QWEN3_ASR_PORT
    } else {
        $Port = 9881
    }
}

$healthUrl = "http://127.0.0.1:$Port/health"
try {
    $health = Invoke-RestMethod -Uri $healthUrl -Method Get -TimeoutSec 2 -ErrorAction Stop
    if ($health -and $health.available -eq $true) {
        Write-Host "Desktop GPU ASR Server already running on 127.0.0.1:$Port ($($health.model))" -ForegroundColor DarkCyan
        return
    }
} catch {
    $existing = Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue
    if ($existing) {
        throw "Port 127.0.0.1:$Port is already in use by another process that did not pass /health"
    }
}

$Py = if ($env:DESKTOP_ASR_PYTHON) {
    $env:DESKTOP_ASR_PYTHON
} elseif (Test-Path -LiteralPath (Join-Path $Root '.venv\Scripts\python.exe') -PathType Leaf) {
    Join-Path $Root '.venv\Scripts\python.exe'
} elseif (Test-Path -LiteralPath (Join-Path $Base '.venv\Scripts\python.exe') -PathType Leaf) {
    Join-Path $Base '.venv\Scripts\python.exe'
} else {
    'python'
}

if ($ModelDir) {
    $env:DESKTOP_ASR_DIR = $ModelDir
} elseif (-not $env:DESKTOP_ASR_DIR -and -not $env:QWEN3_ASR_DIR) {
    $r2t2 = Join-Path $Base 'models\confucius4-r2t2'
    if (Test-Path -LiteralPath (Join-Path $r2t2 'model.safetensors') -PathType Leaf) {
        $env:DESKTOP_ASR_DIR = $r2t2
    } else {
        $env:DESKTOP_ASR_DIR = Join-Path $Base 'models\qwen3-asr-0.6b'
    }
}

if ($Quant) {
    $env:DESKTOP_ASR_QUANT = $Quant
} elseif (-not $env:DESKTOP_ASR_QUANT) {
    $env:DESKTOP_ASR_QUANT = 'bf16'
}

$env:DESKTOP_ASR_PORT = "$Port"
if (-not $env:HF_HUB_OFFLINE) { $env:HF_HUB_OFFLINE = '1' }
if (-not $env:TRANSFORMERS_OFFLINE) { $env:TRANSFORMERS_OFFLINE = '1' }
if (-not $env:HF_HUB_DISABLE_TELEMETRY) { $env:HF_HUB_DISABLE_TELEMETRY = '1' }
$env:PYTHONUTF8 = '1'
$env:PYTHONUNBUFFERED = '1'

$resolvedDir = if ($env:DESKTOP_ASR_DIR) { $env:DESKTOP_ASR_DIR } else { $env:QWEN3_ASR_DIR }
Write-Host "Starting Desktop GPU ASR Server ($resolvedDir, quant=$($env:DESKTOP_ASR_QUANT)) on http://127.0.0.1:$Port ..." -ForegroundColor Cyan
& $Py -u (Join-Path $Root 'asr_server.py')
