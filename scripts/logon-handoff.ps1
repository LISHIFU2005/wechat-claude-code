# =============================================================================
# logon-handoff.ps1 - 把桥接切到交互会话（S4U -> interactive）
# 触发：计划任务 wechat-claude-code-logon (ONLOGON) / watchdog / handoff 任务 / 手动
# 目的：让桥接（含 Claude Code）跑在交互桌面，截图/录屏/桌面操作才正常
#
# 修复要点（2026-10-22）：
#   1. 自杀保护 - 若在桥接进程树内被调用，不能直接 stop（会杀掉自己导致断联），
#      改为派发一个脱离桥接的计划任务实例执行。
#   2. 不再只依赖 boot-instance.flag，改为实际检测桥接进程 SessionId，
#      只要不在交互会话就切换（覆盖 flag 丢失 / 锁屏解锁等场景）。
#   3. 切换后校验，失败自动重试一次。
# =============================================================================

param(
    [switch]$NoSelfDispatch
)

$DATA_DIR   = Join-Path $env:USERPROFILE '.wechat-claude-code'
$FLAG_FILE  = Join-Path $DATA_DIR 'boot-instance.flag'
$PID_FILE   = Join-Path $DATA_DIR 'wechat-claude-code.pid'
$SCRIPT_DIR = Split-Path -Parent $PSCommandPath
$LOG_DIR    = Join-Path $DATA_DIR 'logs'
$LOG_FILE   = Join-Path $LOG_DIR 'handoff.log'

if (-not (Test-Path $LOG_DIR)) {
    New-Item -ItemType Directory -Force -Path $LOG_DIR | Out-Null
}

function Write-Log {
    param([string]$msg)
    $line = (Get-Date -Format 'yyyy-MM-dd HH:mm:ss') + " [pid=$PID] $msg"
    Add-Content -Path $LOG_FILE -Value $line -Encoding UTF8
    Write-Output $line
}

function Get-InteractiveSessionId {
    $explorer = Get-Process -Name explorer -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($explorer) { return $explorer.SessionId }
    return (Get-Process -Id $PID).SessionId
}

function Get-BridgeSessionId {
    if (Test-Path $PID_FILE) {
        $raw = (Get-Content $PID_FILE -Raw)
        if ($raw) { $raw = $raw.Trim() }
        if ($raw -match '^\d+$') {
            $p = Get-Process -Id ([int]$raw) -ErrorAction SilentlyContinue
            if ($p) { return $p.SessionId }
        }
    }
    $node = Get-CimInstance Win32_Process -Filter "Name='node.exe'" -ErrorAction SilentlyContinue
    if ($node) {
        foreach ($n in $node) {
            if ($n.CommandLine -like '*dist/main.js*') {
                $p2 = Get-Process -Id $n.ProcessId -ErrorAction SilentlyContinue
                if ($p2) { return $p2.SessionId }
            }
        }
    }
    return $null
}

function Test-InsideBridge {
    $id = $PID
    for ($i = 0; $i -lt 12; $i++) {
        $p = Get-CimInstance Win32_Process -Filter "ProcessId=$id" -ErrorAction SilentlyContinue
        if (-not $p) { return $false }
        if ($p.Name -eq 'node.exe' -and $p.CommandLine -like '*dist/main.js*') { return $true }
        if (-not $p.ParentProcessId) { return $false }
        if ($p.ParentProcessId -eq 0) { return $false }
        if ($p.ParentProcessId -eq $id) { return $false }
        $id = $p.ParentProcessId
    }
    return $false
}

function Invoke-Daemon {
    param([string]$cmd)
    $out = & (Join-Path $SCRIPT_DIR 'daemon.ps1') $cmd 2>&1
    foreach ($l in $out) { Write-Log ($cmd + ': ' + $l) }
}

Write-Log "handoff invoked (NoSelfDispatch=$NoSelfDispatch)"

# 1) 自杀保护
if (-not $NoSelfDispatch) {
    if (Test-InsideBridge) {
        Write-Log 'SAFETY: inside bridge process tree -> dispatching detached task'
        $d = & schtasks.exe /run /tn 'wechat-claude-code-handoff' 2>&1
        Write-Log ('dispatch result: ' + ($d -join ' '))
        Write-Output 'Handoff dispatched to detached task.'
        exit 0
    }
}

$targetSession = Get-InteractiveSessionId
$bridgeSession = Get-BridgeSessionId
if ($null -eq $bridgeSession) { Write-Log "interactive=$targetSession bridge=<not running>" }
else { Write-Log "interactive=$targetSession bridge=$bridgeSession" }

$flagExists  = Test-Path $FLAG_FILE
$needsSwitch = $false

if ($null -eq $bridgeSession) {
    $needsSwitch = $true
    Write-Log 'bridge not running -> starting in interactive session'
} elseif ($bridgeSession -ne $targetSession) {
    $needsSwitch = $true
    Write-Log "bridge in session $bridgeSession (expected $targetSession) -> switching"
} elseif ($flagExists) {
    $needsSwitch = $true
    Write-Log 'boot flag still present -> switching to be safe'
} else {
    Write-Log "bridge already in interactive session $targetSession -> nothing to do"
}

if (-not $needsSwitch) { exit 0 }

# 2) 执行切换
Invoke-Daemon 'stop'
if (Test-Path $FLAG_FILE) {
    Remove-Item $FLAG_FILE -Force -ErrorAction SilentlyContinue
    Write-Log 'boot flag cleared'
}
Start-Sleep -Seconds 2
Invoke-Daemon 'start'
Start-Sleep -Seconds 4

# 3) 校验
$after = Get-BridgeSessionId
if ($null -eq $after) {
    Write-Log 'VERIFY FAILED: bridge not running -> retry once'
    Invoke-Daemon 'start'
    Start-Sleep -Seconds 4
    $after = Get-BridgeSessionId
}

if ($null -eq $after) {
    Write-Log 'RESULT: FAILED - bridge still not running'
    Write-Output "Handoff failed: bridge not running. See $LOG_FILE"
    exit 1
}

if ($after -eq $targetSession) {
    Write-Log "RESULT: OK - bridge in interactive session $after"
    Write-Output "Handoff complete: bridge is in interactive session $after"
    exit 0
}

Write-Log "RESULT: WARN - bridge in session $after, expected $targetSession"
Write-Output "Handoff warning: session $after (expected $targetSession)"
exit 1
