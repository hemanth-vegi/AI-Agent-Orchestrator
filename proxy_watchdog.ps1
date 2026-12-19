$ErrorActionPreference = 'SilentlyContinue'
$repoDir = "C:\Users\heman\AI-Agent-Orchestrator"
$py = "C:\Users\heman\AppData\Local\Programs\Python\Python311\python.exe"
$proxy = Join-Path $repoDir "orchestrator_proxy.py"
$logsDir = Join-Path $repoDir "logs"
$stdoutLog = Join-Path $logsDir "daemon.out.log"
$stderrLog = Join-Path $logsDir "daemon.err.log"
$watchdogLog = Join-Path $logsDir "watchdog.log"

if (-not (Test-Path $logsDir)) {
    New-Item -ItemType Directory -Path $logsDir -Force | Out-Null
}

function Write-WatchdogLog([string]$msg) {
    $ts = Get-Date -Format "yyyy-MM-dd HH:mm:ss"
    Add-Content -Path $watchdogLog -Value "[$ts] $msg" -Encoding UTF8
}

function Test-ProxyListening {
    try {
        $listeners = [System.Net.NetworkInformation.IPGlobalProperties]::GetIPGlobalProperties().GetActiveTcpListeners()
        foreach ($ep in $listeners) {
            if ($ep.Port -eq 8765) {
                return $true
            }
        }
    } catch {}
    try {
        $tcp = New-Object System.Net.Sockets.TcpClient
        $iar = $tcp.BeginConnect("127.0.0.1", 8765, $null, $null)
        $ok = $iar.AsyncWaitHandle.WaitOne(800, $false)
        if ($ok -and $tcp.Connected) {
            $tcp.EndConnect($iar)
            $tcp.Close()
            return $true
        }
        $tcp.Close()
    } catch {}
    return $false
}

# Single-instance guard: terminate any other proxy_watchdog.ps1 instances
try {
    $others = Get-CimInstance Win32_Process -ErrorAction SilentlyContinue | Where-Object {
        $_.ProcessId -ne $PID -and
        $_.Name -match '^(powershell|pwsh)(\.exe)?$' -and
        $_.CommandLine -like '*proxy_watchdog.ps1*'
    }
    foreach ($o in $others) {
        Stop-Process -Id $o.ProcessId -Force -ErrorAction SilentlyContinue
    }
} catch {}

Write-WatchdogLog "Watchdog started (PID $PID) monitoring listening port 8765"

while ($true) {
    $isUp = Test-ProxyListening

    if (-not $isUp) {
        # Double-check after 500ms before killing anything, in case process is mid-bind
        Start-Sleep -Milliseconds 500
        $isUp = Test-ProxyListening
    }

    if (-not $isUp) {
        Write-WatchdogLog "Port 8765 not listening; restarting orchestrator_proxy.py via WMI..."
        try {
            $proxyProcs = Get-CimInstance Win32_Process -Filter "Name like 'python%.exe'" -ErrorAction SilentlyContinue |
                Where-Object { $_.CommandLine -like '*orchestrator_proxy.py*' } |
                Select-Object -ExpandProperty ProcessId
            $killPids = @()
            if ($proxyProcs) { $killPids += $proxyProcs }
            $killPids = $killPids | Where-Object { $_ -gt 4 -and $_ -ne $PID } | Select-Object -Unique
            foreach ($kp in $killPids) {
                Stop-Process -Id $kp -Force -ErrorAction SilentlyContinue
            }
            if ($killPids) {
                Start-Sleep -Milliseconds 300
            }

            $si = ([wmiclass]"Win32_ProcessStartup").CreateInstance()
            $si.ShowWindow = [uint16]0
            $cmdLine = "cmd.exe /c `"`"$py`" -u `"$proxy`" >> `"$stdoutLog`" 2>> `"$stderrLog`"`""
            $wmi = ([wmiclass]"Win32_Process").Create($cmdLine, $repoDir, $si)
            if ($wmi -and $wmi.ReturnValue -eq 0 -and $wmi.ProcessId) {
                Write-WatchdogLog "Restarted orchestrator_proxy.py via WMI Win32_Process.Create (PID $($wmi.ProcessId))."
            } else {
                $proc = Start-Process -FilePath $py `
                    -ArgumentList @("-u", "`"$proxy`"") `
                    -WorkingDirectory $repoDir `
                    -RedirectStandardOutput $stdoutLog `
                    -RedirectStandardError $stderrLog `
                    -WindowStyle Hidden `
                    -PassThru
                Write-WatchdogLog "Restarted orchestrator_proxy.py via Start-Process fallback (PID $($proc.Id))."
            }

            # Allow newly spawned proxy up to 6s to import dependencies and bind port 8765
            for ($w = 0; $w -lt 12; $w++) {
                Start-Sleep -Milliseconds 500
                if (Test-ProxyListening) {
                    break
                }
            }
        } catch {
            Write-WatchdogLog "Watchdog restart error: $_"
        }
    }

    Start-Sleep -Seconds 2
}
