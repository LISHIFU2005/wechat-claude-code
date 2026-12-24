# =============================================================================
# wechat-claude-code Windows daemon manager (PowerShell)
# Supports: start / stop / restart / status / logs / setup-autostart / remove-autostart
# =============================================================================

$DATA_DIR = "$env:USERPROFILE\.wechat-claude-code"
$PROJECT_DIR = Split-Path -Parent (Split-Path -Parent $PSCommandPath)
$PID_FILE = Join-Path $DATA_DIR "wechat-claude-code.pid"
$KEEPAWAKE_PID_FILE = Join-Path $DATA_DIR "keepawake.pid"
$SCRIPT_DIR = Split-Path -Parent $PSCommandPath

function Get-DaemonPid {
    if (Test-Path $PID_FILE) {
        $savedPid = Get-Content $PID_FILE -Raw
        if ($savedPid -match '^\d+$') {
            $proc = Get-Process -Id ([int]$savedPid) -ErrorAction SilentlyContinue
            if ($proc) { return [int]$savedPid }
        }
    }
    # Fallback: search node process
    $proc = Get-Process -Name "node" -ErrorAction SilentlyContinue |
        Where-Object { $_.MainWindowTitle -eq "" } |
        Select-Object -First 1
    # Check by PID file first, since CommandLine property may not be accessible
    return $null
}

function Get-KeepAwakePid {
    if (Test-Path $KEEPAWAKE_PID_FILE) {
        $savedPid = Get-Content $KEEPAWAKE_PID_FILE -Raw
        if ($savedPid -match '^\d+$') {
            $proc = Get-Process -Id ([int]$savedPid) -ErrorAction SilentlyContinue
            if ($proc) { return [int]$savedPid }
        }
    }
    return $null
}

function Start-Daemon {
    # 跨进程锁：开机任务 / 登录任务 / watchdog / 启动文件夹会在同一时刻都调
    # "daemon.ps1 start"。2026-12-19 曾因没有锁而同时起了两个 node 桥接
    # （每条微信消息被回了两次）。这里用命名互斥量把「检查 + 启动」串行化。
    $startMutex = New-Object System.Threading.Mutex($false, "wechat-claude-code-daemon-start")
    $lockTaken = $false
    try { $lockTaken = $startMutex.WaitOne(20000) } catch { $lockTaken = $true }
    if (-not $lockTaken) { Write-Output "Another start is in progress; skip"; return }
    try {
        $existingPid = Get-DaemonPid
        if ($existingPid) {
            Write-Output "Already running (PID: $existingPid)"
            return
        }

        New-Item -ItemType Directory -Force -Path (Join-Path $DATA_DIR "logs") | Out-Null

        $nodeBin = (Get-Command node -ErrorAction SilentlyContinue).Source
        if (-not $nodeBin) {
            Write-Error "Node.js not found in PATH"
            return
        }

        $stdoutLog = Join-Path $DATA_DIR "logs\stdout.log"
        $stderrLog = Join-Path $DATA_DIR "logs\stderr.log"

        Write-Output "Starting wechat-claude-code daemon..."

        $proc = Start-Process -FilePath $nodeBin `
            -ArgumentList "dist/main.js", "start" `
            -WorkingDirectory $PROJECT_DIR `
            -WindowStyle Hidden `
            -RedirectStandardOutput $stdoutLog `
            -RedirectStandardError $stderrLog `
            -PassThru

        $proc.Id | Out-File -FilePath $PID_FILE -NoNewline -Encoding ascii
        Write-Output "Daemon started (PID: $($proc.Id))"

        # Also disable hibernate timeout (set to 0 = never) to prevent 3h auto-hibernate
        try {
            powercfg /change -hibernate-timeout-ac 0 2>&1 | Out-Null
            powercfg /change -hibernate-timeout-dc 0 2>&1 | Out-Null
            Write-Output "Hibernate disabled (set to never)"
        } catch {
            Write-Output "Note: Could not disable hibernate (may need admin)"
        }

        # Start keep-awake companion process
        Start-KeepAwake $proc.Id

        Write-Output "Logs: $stdoutLog"
    }
    finally {
        try { $startMutex.ReleaseMutex() } catch { }
        try { $startMutex.Dispose() } catch { }
    }
}

function Start-KeepAwake {
    param([int]$DaemonPid)
    $keepAwakeScript = Join-Path $SCRIPT_DIR "keep-awake.ps1"

    if (-not (Test-Path $keepAwakeScript)) {
        Write-Output "Warning: keep-awake.ps1 not found at $keepAwakeScript"
        return
    }

    # Kill any stale keep-awake
    $staleKAPid = Get-KeepAwakePid
    if ($staleKAPid) {
        Stop-Process -Id $staleKAPid -Force -ErrorAction SilentlyContinue
    }

    $kaProc = Start-Process -FilePath "powershell.exe" `
        -ArgumentList "-ExecutionPolicy", "Bypass", "-WindowStyle", "Hidden", "-File", $keepAwakeScript, "-ParentPid", $DaemonPid `
        -WindowStyle Hidden `
        -PassThru

    $kaProc.Id | Out-File -FilePath $KEEPAWAKE_PID_FILE -NoNewline -Encoding ascii
    Write-Output "Keep-awake activated (PID: $($kaProc.Id)) - system will not sleep while daemon runs"
}

function Stop-KeepAwake {
    $kaPid = Get-KeepAwakePid
    if ($kaPid) {
        Stop-Process -Id $kaPid -Force -ErrorAction SilentlyContinue
        Write-Output "Keep-awake released"
    }
    if (Test-Path $KEEPAWAKE_PID_FILE) { Remove-Item $KEEPAWAKE_PID_FILE -Force }

    # Restore hibernate timeout to default (3 hours = 10800 seconds)
    try {
        powercfg /change -hibernate-timeout-ac 10800 2>&1 | Out-Null
        powercfg /change -hibernate-timeout-dc 10800 2>&1 | Out-Null
    } catch { }
}

function Stop-Daemon {
    $daemonPid = Get-DaemonPid
    if (-not $daemonPid) {
        Write-Output "Not running"
        Cleanup-Files
        return
    }

    Write-Output "Stopping daemon (PID: $daemonPid)..."

    # Kill keep-awake first
    Stop-KeepAwake

    Stop-Process -Id $daemonPid -Force -ErrorAction SilentlyContinue
    Start-Sleep -Seconds 1

    # Verify stopped
    $proc = Get-Process -Id $daemonPid -ErrorAction SilentlyContinue
    if ($proc) {
        Write-Output "Process still running, force killing..."
        $proc.Kill()
    }

    Cleanup-Files
    Write-Output "Stopped"
}

function Cleanup-Files {
    if (Test-Path $PID_FILE) { Remove-Item $PID_FILE -Force }
    if (Test-Path $KEEPAWAKE_PID_FILE) { Remove-Item $KEEPAWAKE_PID_FILE -Force }
}

function Show-Status {
    $daemonPid = Get-DaemonPid
    $kaPid = Get-KeepAwakePid

    if ($daemonPid) {
        $proc = Get-Process -Id $daemonPid -ErrorAction SilentlyContinue
        $startTime = "unknown"
        if ($proc -and $proc.StartTime) { try { $startTime = $proc.StartTime.ToString("yyyy-MM-dd HH:mm:ss") } catch { $startTime = "unknown" } }
        $memMB = if ($proc) { [math]::Round($proc.WorkingSet64 / 1MB, 1) } else { "?" }
        Write-Output "Daemon:   Running (PID: $daemonPid, Started: $startTime, Memory: ${memMB}MB)"
    } else {
        Write-Output "Daemon:   Not running"
    }

    if ($kaPid) {
        Write-Output "KeepAwake: Active (PID: $kaPid) - screen will stay on, system won't sleep"
    } else {
        Write-Output "KeepAwake: Inactive"
    }
}

function Show-Logs {
    $logDir = Join-Path $DATA_DIR "logs"
    if (-not (Test-Path $logDir)) {
        Write-Output "No logs found"
        return
    }

    $logFiles = @("stdout.log", "stderr.log")
    foreach ($f in $logFiles) {
        $path = Join-Path $logDir $f
        if (Test-Path $path) {
            Write-Output "=== $f ==="
            Get-Content $path -Tail 50
            Write-Output ""
        }
    }
}

function Register-Autostart {
    $startupDir = [Environment]::GetFolderPath('Startup')
    $scriptPath = Join-Path $SCRIPT_DIR "daemon.ps1"
    $cmdPath = Join-Path $startupDir "wechat-claude-code.cmd"

    if (Test-Path $cmdPath) {
        Write-Output "Autostart already registered. Removing old one..."
        Remove-Item $cmdPath -Force
    }

    $cmdContent = "@echo off`r`nstart /min powershell.exe -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$scriptPath`" start"
    $cmdContent | Out-File -FilePath $cmdPath -Encoding ASCII

    if (Test-Path $cmdPath) {
        Write-Output "Autostart registered: wechat-claude-code will start on Windows login"
        Write-Output "  Location:  $cmdPath"
        Write-Output "  Method:    Startup folder (no admin required)"
    } else {
        Write-Error "Failed to create autostart entry"
    }
}

function Remove-Autostart {
    $startupDir = [Environment]::GetFolderPath('Startup')
    $cmdPath = Join-Path $startupDir "wechat-claude-code.cmd"

    if (-not (Test-Path $cmdPath)) {
        Write-Output "No autostart entry found"
        return
    }
    Remove-Item $cmdPath -Force
    if (-not (Test-Path $cmdPath)) {
        Write-Output "Autostart removed"
    } else {
        Write-Error "Failed to remove autostart entry"
    }
}

# =============================================================================
# Main dispatcher
# =============================================================================

$command = $args[0]

switch ($command) {
    "start"            { Start-Daemon }
    "stop"             { Stop-Daemon }
    "restart"          { Stop-Daemon; Start-Sleep -Seconds 1; Start-Daemon }
    "status"           { Show-Status }
    "logs"             { Show-Logs }
    "setup-autostart"  { Register-Autostart }
    "remove-autostart" { Remove-Autostart }
    default {
        Write-Output "Usage: daemon.ps1 {start|stop|restart|status|logs|setup-autostart|remove-autostart}"
        Write-Output "Platform: Windows (PowerShell)"
        Write-Output ""
        Write-Output "Commands:"
        Write-Output "  start            Start daemon + keep-awake (prevents sleep & display off)"
        Write-Output "  stop             Stop daemon + release keep-awake"
        Write-Output "  restart          Restart daemon"
        Write-Output "  status           Show daemon & keep-awake running status"
        Write-Output "  logs             Show recent daemon logs"
        Write-Output "  setup-autostart  Register Windows scheduled task (auto-start on login)"
        Write-Output "  remove-autostart Remove Windows scheduled task"
    }
}


