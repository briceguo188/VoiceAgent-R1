[CmdletBinding()]
param(
    [switch]$CheckOnly,
    [int]$Port = 0,
    [string]$Endpoint = '',
    [string]$CaCert = '',
    [string]$TokenFile = ''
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

$gpuPy = if ($env:DESKTOP_ASR_PYTHON) {
    $env:DESKTOP_ASR_PYTHON
} else {
    Join-Path $Root '.venv\Scripts\python.exe'
}
$chanPy = if ($env:DESKTOP_BRIDGE_PYTHON) {
    $env:DESKTOP_BRIDGE_PYTHON
} elseif (Test-Path -LiteralPath (Join-Path $Base '.venv\Scripts\python.exe') -PathType Leaf) {
    Join-Path $Base '.venv\Scripts\python.exe'
} else {
    $gpuPy
}

$server = Join-Path $Root 'asr_server.py'
$worker = Join-Path $Root 'desktop_asr.py'

$caPath = if ($CaCert) {
    $CaCert
} elseif ($env:R1_CA_CERT) {
    $env:R1_CA_CERT
} else {
    Join-Path $Base 'private\gateway.pem'
}

$tokPath = if ($TokenFile) {
    $TokenFile
} elseif ($env:R1_ASR_TOKEN_FILE) {
    $env:R1_ASR_TOKEN_FILE
} else {
    Join-Path $Base 'private\asr'
}
$hasInlineToken = -not [string]::IsNullOrWhiteSpace($env:R1_ASR_TOKEN)

$resolvedModelDir = if ($env:DESKTOP_ASR_DIR) {
    $env:DESKTOP_ASR_DIR
} elseif ($env:QWEN3_ASR_DIR) {
    $env:QWEN3_ASR_DIR
} else {
    $r2t2Dir = Join-Path $Base 'models\confucius4-r2t2'
    if (Test-Path -LiteralPath (Join-Path $r2t2Dir 'model.safetensors') -PathType Leaf) {
        $r2t2Dir
    } else {
        Join-Path $Base 'models\qwen3-asr-0.6b'
    }
}
$hasModel = Test-Path -LiteralPath (Join-Path $resolvedModelDir 'model.safetensors') -PathType Leaf
$modelName = Split-Path -Leaf $resolvedModelDir

$requiredFiles = @($gpuPy, $chanPy, $server, $worker, $caPath)
if (-not $hasInlineToken) {
    $requiredFiles += $tokPath
}
foreach ($file in $requiredFiles) {
    if (-not (Test-Path -LiteralPath $file -PathType Leaf)) {
        throw "Missing local desktop ASR component: $file"
    }
}
if (-not $hasModel) {
    throw "Missing local desktop ASR model weights in $resolvedModelDir"
}

$health = $null
try {
    $resp = Invoke-RestMethod -Uri "http://127.0.0.1:$Port/health" -Method Get -TimeoutSec 2 -ErrorAction Stop
    if ($resp -and $resp.available -eq $true) {
        $health = $resp
    }
} catch {
    $health = $null
}

$pyProcs = @(Get-CimInstance Win32_Process -Filter "Name='python.exe'" -ErrorAction SilentlyContinue)
$serverProc = @($pyProcs | Where-Object { $_.CommandLine -and $_.CommandLine.IndexOf($server, [System.StringComparison]::OrdinalIgnoreCase) -ge 0 })
$channelProc = @($pyProcs | Where-Object { $_.CommandLine -and $_.CommandLine.IndexOf($worker, [System.StringComparison]::OrdinalIgnoreCase) -ge 0 })

$serverRunning = [bool]($health -ne $null -or $serverProc.Count -gt 0)
$channelRunning = [bool]($channelProc.Count -gt 0)

if ($CheckOnly) {
    [pscustomobject]@{
        Installed      = $true
        ServerHealthy  = [bool]($health -ne $null)
        ServerRunning  = $serverRunning
        ChannelRunning = $channelRunning
        Running        = [bool]($serverRunning -and $channelRunning)
        Model          = if ($health -and $health.model) { $health.model } else { $modelName }
        Streaming      = if ($health) { [bool]$health.streaming } else { $false }
        Quant          = if ($health -and $health.quant) { $health.quant } else { if ($env:DESKTOP_ASR_QUANT) { $env:DESKTOP_ASR_QUANT } else { 'bf16' } }
    }
    return
}

$env:DESKTOP_ASR_PORT = "$Port"
if (-not $env:LOCAL_ASR_HTTP) { $env:LOCAL_ASR_HTTP = "http://127.0.0.1:$Port" }
if (-not $env:LOCAL_ASR_WS) { $env:LOCAL_ASR_WS = "ws://127.0.0.1:$Port/ws/stream" }
if ($Endpoint) { $env:R1_ASR_ENDPOINT = $Endpoint }
if ($CaCert) { $env:R1_CA_CERT = $CaCert }
if ($TokenFile) { $env:R1_ASR_TOKEN_FILE = $TokenFile }

if (-not $serverRunning) {
    $portBusy = Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue
    if ($portBusy) {
        throw "Port 127.0.0.1:$Port is occupied by a non-ASR process; set DESKTOP_ASR_PORT to another port"
    }
    Start-Process -WindowStyle Hidden -FilePath $gpuPy -ArgumentList @('-B', '-u', ('"' + $server + '"')) -WorkingDirectory $Base
}
if (-not $channelRunning) {
    Start-Process -WindowStyle Hidden -FilePath $chanPy -ArgumentList @('-B', '-u', ('"' + $worker + '"')) -WorkingDirectory $Base
}
