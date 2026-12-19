$repoDir = "C:\Users\heman\AI-Agent-Orchestrator"
Set-Location $repoDir
if (-not (Test-Path "$repoDir\logs")) {
    New-Item -ItemType Directory -Path "$repoDir\logs" -Force | Out-Null
}

# 1. Terminate stale proxy_watchdog.ps1 processes
$staleWatchdogs = Get-CimInstance Win32_Process -ErrorAction SilentlyContinue |
    Where-Object {
        $_.ProcessId -ne $PID -and
        $_.Name -match '^(powershell|pwsh)(\.exe)?$' -and
        $_.CommandLine -like '*proxy_watchdog.ps1*'
    }
foreach ($wd in $staleWatchdogs) {
    try {
        Stop-Process -Id $wd.ProcessId -Force -ErrorAction Stop
        Write-Host "Terminated stale watchdog PID $($wd.ProcessId)."
    } catch {
        Write-Warning "Failed to terminate watchdog PID $($wd.ProcessId): $_"
    }
}

# 2. Clear dead/hung processes on port 8765 and stale orchestrator_proxy.py workers
$connections = Get-NetTCPConnection -LocalPort 8765 -ErrorAction SilentlyContinue |
    Where-Object { $_.OwningProcess -gt 4 -and ($_.State -eq 'Listen' -or $_.RemotePort -eq 0) }
$proxyProcs = Get-CimInstance Win32_Process -Filter "Name like 'python%.exe'" -ErrorAction SilentlyContinue |
    Where-Object { $_.CommandLine -like '*orchestrator_proxy.py*' } |
    Select-Object -ExpandProperty ProcessId
$targetPids = @()
if ($connections) {
    $targetPids += ($connections | Select-Object -ExpandProperty OwningProcess)
}
if ($proxyProcs) {
    $targetPids += $proxyProcs
}
$targetPids = $targetPids | Where-Object { $_ -gt 4 -and $_ -ne $PID } | Select-Object -Unique
if ($targetPids) {
    foreach ($p in $targetPids) {
        try {
            Stop-Process -Id $p -Force -ErrorAction Stop
            Write-Host "Terminated lingering process $p on port 8765."
        } catch {
            Write-Warning "Failed to terminate PID ${p}: $_"
        }
    }
    Start-Sleep -Milliseconds 750
}

$py = "C:\Users\heman\AppData\Local\Programs\Python\Python311\python.exe"
$proxy = Join-Path $repoDir "orchestrator_proxy.py"
$watchdog = Join-Path $repoDir "proxy_watchdog.ps1"
$stdoutLog = Join-Path $repoDir "logs\daemon.out.log"
$stderrLog = Join-Path $repoDir "logs\daemon.err.log"

Write-Host "Starting orchestrator_proxy.py via WMI Win32_Process.Create (detached from job objects)..."
$si = ([wmiclass]"Win32_ProcessStartup").CreateInstance()
$si.ShowWindow = [uint16]0

$proxyCmd = "cmd.exe /c `"`"$py`" -u `"$proxy`" >> `"$stdoutLog`" 2>> `"$stderrLog`"`""
$proxyWmi = ([wmiclass]"Win32_Process").Create($proxyCmd, $repoDir, $si)

$proxyShellPid = $null
if ($proxyWmi -and $proxyWmi.ReturnValue -eq 0 -and $proxyWmi.ProcessId) {
    $proxyShellPid = $proxyWmi.ProcessId
} else {
    $proc = Start-Process -FilePath $py `
        -ArgumentList @("-u", "`"$proxy`"") `
        -WorkingDirectory $repoDir `
        -RedirectStandardOutput $stdoutLog `
        -RedirectStandardError $stderrLog `
        -WindowStyle Hidden `
        -PassThru
    $proxyShellPid = $proc.Id
}

$ready = $false
for ($i = 0; $i -lt 20; $i++) {
    Start-Sleep -Milliseconds 500
    try {
        $resp = Invoke-RestMethod -Uri "http://127.0.0.1:8765/health" -Method Get -TimeoutSec 2 -ErrorAction Stop
        if ($resp -and $resp.status -eq "ok") {
            $ready = $true
            break
        }
    } catch {}
}

if (-not $ready) {
    Write-Host "ERROR: Proxy daemon failed to start on port 8765." -ForegroundColor Red
    if (Test-Path $stderrLog) {
        Get-Content $stderrLog -Tail 20 | ForEach-Object { Write-Host $_ }
    }
    exit 1
}

$actualProxyProc = Get-CimInstance Win32_Process -Filter "Name like 'python%.exe'" -ErrorAction SilentlyContinue |
    Where-Object { $_.CommandLine -like '*orchestrator_proxy.py*' } |
    Select-Object -First 1
$actualProxyPid = if ($actualProxyProc) { $actualProxyProc.ProcessId } else { $proxyShellPid }

# 3. Launch immortal watchdog via WMI in hidden background PowerShell window
$wdCmd = "powershell.exe -NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File `"$watchdog`""
$wdWmi = ([wmiclass]"Win32_Process").Create($wdCmd, $repoDir, $si)
$wdPid = $null
if ($wdWmi -and $wdWmi.ReturnValue -eq 0 -and $wdWmi.ProcessId) {
    $wdPid = $wdWmi.ProcessId
} else {
    $wdProc = Start-Process -FilePath "powershell.exe" `
        -ArgumentList @("-NoProfile", "-WindowStyle", "Hidden", "-ExecutionPolicy", "Bypass", "-File", "`"$watchdog`"") `
        -WorkingDirectory $repoDir `
        -WindowStyle Hidden `
        -PassThru
    $wdPid = $wdProc.Id
}

# 4. Install Windows Startup launcher + Scheduled Task so proxy + watchdog persist across reboots
$startupDir = Join-Path $env:APPDATA "Microsoft\Windows\Start Menu\Programs\Startup"
if (-not (Test-Path $startupDir)) {
    New-Item -ItemType Directory -Path $startupDir -Force | Out-Null
}
$startupBat = Join-Path $startupDir "start_orchestrator_proxy.bat"
$batContent = "@echo off`r`npowershell.exe -NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File `"$repoDir\daemon_manager.ps1`"`r`n"
[System.IO.File]::WriteAllText($startupBat, $batContent, [System.Text.Encoding]::ASCII)

$taskAction = "powershell.exe -NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File `"$repoDir\proxy_watchdog.ps1`""
try {
    & schtasks.exe /Create /TN "AI_Agent_Orchestrator_Watchdog" /TR $taskAction /SC ONLOGON /F 2>$null | Out-Null
} catch {}

Write-Host "SUCCESS: Orchestrator proxy daemon (PID $actualProxyPid) and watchdog (PID $wdPid) are online on port 8765!" -ForegroundColor Green
Write-Host "Startup launcher installed: $startupBat"
exit 0
