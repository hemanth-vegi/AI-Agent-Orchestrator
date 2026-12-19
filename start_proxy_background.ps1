# Auto-Start Background Daemon Script for AI Agent Orchestrator Proxy (Port 8765)
param(
    [int]$Port = 8765,
    [string]$PythonExe = "C:\Users\heman\AppData\Local\Programs\Python\Python311\python.exe",
    [int]$TimeoutSeconds = 15,
    [switch]$Restart
)

$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $scriptDir

$logsDir = Join-Path $scriptDir "logs"
if (-not (Test-Path $logsDir)) {
    New-Item -ItemType Directory -Path $logsDir -Force | Out-Null
}
$logFile = Join-Path $logsDir "proxy.log"
$errFile = Join-Path $logsDir "proxy_err.log"
$proxyScript = Join-Path $scriptDir "orchestrator_proxy.py"

foreach ($f in @($logFile, $errFile)) {
    if (Test-Path $f) {
        try {
            if ((Get-Item $f).Length -gt 5MB) {
                $backupLog = "$f.1"
                if (Test-Path $backupLog) { Remove-Item $backupLog -Force -ErrorAction SilentlyContinue }
                Move-Item $f $backupLog -Force -ErrorAction SilentlyContinue
            }
        } catch {}
    }
}

Write-Host "=== AI-Agent-Orchestrator Proxy Daemon Manager ===" -ForegroundColor Cyan
Write-Host "Checking port $Port..."

$healthy = $false
$conn = Get-NetTCPConnection -LocalPort $Port -ErrorAction SilentlyContinue | Where-Object { $_.State -eq "Listen" -and $_.OwningProcess -gt 4 }
if ($conn) {
    $needsRestart = [bool]$Restart
    if (-not $needsRestart) {
        try {
            $proc = Get-Process -Id $conn[0].OwningProcess -ErrorAction Stop
            $procStart = $proc.StartTime
            $watchFiles = @()
            $envPath = Join-Path $scriptDir ".env"
            if (Test-Path $envPath) { $watchFiles += Get-Item $envPath }
            $watchFiles += Get-ChildItem $scriptDir -Filter "*.py" -File -ErrorAction SilentlyContinue
            foreach ($wf in $watchFiles) {
                if ($wf.LastWriteTime -gt $procStart) {
                    Write-Host "Detected updated $($wf.Name) newer than proxy PID $($proc.Id); scheduling clean restart..." -ForegroundColor Yellow
                    $needsRestart = $true
                    break
                }
            }
        } catch {
            # Ignore process timestamp check errors
        }
    }

    if (-not $needsRestart) {
        try {
            $probe = Invoke-RestMethod -Uri "http://127.0.0.1:$Port/health" -Method GET -TimeoutSec 2 -ErrorAction Stop
            if ($probe -and $probe.status -eq "ok") {
                $healthy = $true
                Write-Host "Port $Port is ALREADY listening and up-to-date (PID: $($conn[0].OwningProcess))." -ForegroundColor Green
            }
        } catch {
            $healthy = $false
        }
    }

    if ($needsRestart -or (-not $healthy)) {
        $reason = if ($Restart) { "-Restart requested" } elseif ($needsRestart) { ".env or .py updated" } else { "Stale/unhealthy listener" }
        Write-Host "$reason on port $Port; stopping PID(s) before clean restart..." -ForegroundColor Yellow
        foreach ($c in $conn) {
            if ($c.OwningProcess -gt 4) {
                Stop-Process -Id $c.OwningProcess -Force -ErrorAction SilentlyContinue
            }
        }
        Start-Sleep -Milliseconds 700
        $healthy = $false
        $conn = $null
    }
}

if (-not $healthy) {
    Write-Host "Starting orchestrator_proxy.py in background..." -ForegroundColor Yellow
    
    Start-Process -FilePath $PythonExe `
        -ArgumentList "-u `"$proxyScript`"" `
        -WorkingDirectory $scriptDir `
        -RedirectStandardOutput $logFile `
        -RedirectStandardError $errFile `
        -WindowStyle Hidden
}

# Health Check: Poll /health and /v1/models until HTTP 200
Write-Host "Verifying http://127.0.0.1:$Port/health and /v1/models..."
$deadline = (Get-Date).AddSeconds($TimeoutSeconds)

while ((-not $healthy) -and ((Get-Date) -lt $deadline)) {
    try {
        $h = Invoke-RestMethod -Uri "http://127.0.0.1:$Port/health" -Method GET -TimeoutSec 2 -ErrorAction Stop
        $res = Invoke-RestMethod -Uri "http://127.0.0.1:$Port/v1/models" -Method GET -TimeoutSec 2 -ErrorAction Stop
        if ($h -and $h.status -eq "ok" -and $res -and $res.data) {
            $healthy = $true
            break
        }
    } catch {
        Start-Sleep -Milliseconds 500
    }
}

if ($healthy) {
    Write-Host "SUCCESS: Orchestrator Proxy is healthy and responding on http://127.0.0.1:$Port" -ForegroundColor Green
    exit 0
} else {
    Write-Error "TIMEOUT: Orchestrator Proxy did not become healthy within $TimeoutSeconds seconds. Check $logFile"
    exit 1
}
