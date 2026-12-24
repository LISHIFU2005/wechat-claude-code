# =============================================================================
# boot-launch.ps1 - 开机（无需登录）时启动微信桥接
# 由计划任务 "wechat-claude-code-boot" (ONSTART, S4U) 调用
# 在后台会话中运行，等待用户登录后由 logon-handoff.ps1 接管
# =============================================================================

$USER_HOME = if ($env:USERPROFILE) { $env:USERPROFILE } else { Join-Path $env:SystemDrive ('Users\' + $env:USERNAME) }
$LOG_FILE  = Join-Path $USER_HOME 'Documents\ClaudeCode\boot-launch.log'

function Log($msg) {
    Add-Content -Path $LOG_FILE -Value "$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') $msg" -Encoding UTF8
}

# S4U 任务不会加载用户配置文件，必须显式设置用户环境
$env:USERPROFILE  = $USER_HOME
$env:HOME         = $USER_HOME
$env:USERNAME     = $env:USERNAME
$env:HOMEDRIVE    = 'C:'
$env:HOMEPATH     = $USER_HOME.Substring(2)
$env:APPDATA      = Join-Path $USER_HOME 'AppData\Roaming'
$env:LOCALAPPDATA = Join-Path $USER_HOME 'AppData\Local'
$env:PATH = (Join-Path $USER_HOME "AppData\Local\Microsoft\WinGet\Links") + ";C:\Program Files\nodejs;" + (Join-Path $USER_HOME ".local\bin") + ";" + $env:PATH

Log "boot-launch start; whoami=$(whoami); USERPROFILE=$env:USERPROFILE; node=$((Get-Command node -ErrorAction SilentlyContinue).Source)"

$DATA_DIR  = Join-Path $USER_HOME '.wechat-claude-code'
$FLAG_FILE = Join-Path $DATA_DIR 'boot-instance.flag'
$SCRIPT_DIR = Split-Path -Parent $PSCommandPath

New-Item -ItemType Directory -Force -Path $DATA_DIR | Out-Null
"boot" | Out-File -FilePath $FLAG_FILE -NoNewline -Encoding ascii
Log "flag written: $FLAG_FILE"

# 启动桥接（daemon.ps1 自带 PID 检查，不会重复启动）
& "$SCRIPT_DIR\daemon.ps1" start *>> $LOG_FILE
Log "daemon.ps1 returned"
