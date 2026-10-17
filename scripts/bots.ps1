# =============================================================================
# wechat-claude-code Multi-Bot Manager
# Usage: bots.ps1 {create|list|start|stop|restart|config|delete} [bot-name]
# =============================================================================

$BOTS_DIR = "$env:USERPROFILE\.wechat-claude-code\bots"
$BOTS_JSON = Join-Path $BOTS_DIR "bots.json"
$PROJECT_DIR = Split-Path -Parent (Split-Path -Parent $PSCommandPath)

# ── Helpers ──────────────────────────────────────────────────────────────────

function Load-Bots {
    if (-not (Test-Path $BOTS_JSON)) {
        @{} | ConvertTo-Json | Out-File -FilePath $BOTS_JSON -Encoding utf8
        return @{}
    }
    try {
        $json = Get-Content $BOTS_JSON -Raw -Encoding utf8
        $obj = ConvertFrom-Json $json
        $hash = @{}
        foreach ($prop in $obj.PSObject.Properties) {
            $hash[$prop.Name] = $prop.Value
        }
        return $hash
    } catch { return @{} }
}

function Save-Bots($bots) {
    New-Item -ItemType Directory -Force -Path $BOTS_DIR | Out-Null
    $bots | ConvertTo-Json -Depth 5 | Out-File -FilePath $BOTS_JSON -Encoding utf8
}

function Get-BotDir($name) {
    Join-Path $BOTS_DIR $name
}

function Get-BotPid($name) {
    $pidFile = Join-Path (Get-BotDir $name) "daemon.pid"
    if (Test-Path $pidFile) {
        $p = Get-Content $pidFile -Raw
        if ($p -match '^\d+$' -and (Get-Process -Id ([int]$p) -ErrorAction SilentlyContinue)) {
            return [int]$p
        }
    }
    return $null
}

function Get-BotConfig($name) {
    $configPath = Join-Path (Get-BotDir $name) "config.json"
    if (Test-Path $configPath) {
        $json = Get-Content $configPath -Raw -Encoding utf8
        $obj = ConvertFrom-Json $json
        $hash = @{}
        foreach ($prop in $obj.PSObject.Properties) {
            $hash[$prop.Name] = $prop.Value
        }
        return $hash
    }
    return $null
}

# ── Commands ─────────────────────────────────────────────────────────────────

function Create-Bot($name) {
    $bots = Load-Bots
    if ($bots.ContainsKey($name)) {
        Write-Output "Bot '$name' 已存在"
        return
    }

    $botDir = Get-BotDir $name
    New-Item -ItemType Directory -Force -Path $botDir | Out-Null
    New-Item -ItemType Directory -Force -Path (Join-Path $botDir "logs") | Out-Null

    Write-Output "创建 Bot: $name"
    Write-Output ""
    Write-Output "即将弹出二维码，请用对应的微信号扫码绑定..."
    Write-Output ""

    # Run setup with isolated data dir
    $env:WCC_DATA_DIR = $botDir
    $setupResult = & node "$PROJECT_DIR\dist\main.js" setup 2>&1
    Write-Output $setupResult

    # Check if account was created
    $accountDir = Join-Path $botDir "accounts"
    $hasAccount = (Test-Path $accountDir) -and (Get-ChildItem $accountDir -Filter "*.json" | Select-Object -First 1)

    if (-not $hasAccount) {
        Write-Output "绑定失败，请重试"
        Remove-Item $botDir -Recurse -Force -ErrorAction SilentlyContinue
        return
    }

    # Register bot with defaults
    $bots[$name] = @{
        name = $name
        description = ""
        icon = "[机器]"
        systemPrompt = ""
        model = ""
        workingDir = "$env:USERPROFILE\Documents\ClaudeCode"
        createdAt = (Get-Date -Format "yyyy-MM-dd HH:mm:ss")
    }
    Save-Bots $bots

    Write-Output ""
    Write-Output "Bot '$name' 创建成功! 接下来配置人设:"
    Write-Output "  bots.ps1 config $name"
}

function Show-List {
    $bots = Load-Bots
    if ($bots.Count -eq 0) {
        Write-Output "还没有 Bot，创建一个: bots.ps1 create [名称]"
        return
    }

    Write-Output "名称              状态       PID    描述"
    Write-Output "────────────────   ────      ─────  ──────"

    foreach ($name in $bots.Keys) {
        $bot = $bots[$name]
        $botPid = Get-BotPid $name
        $status = if ($botPid) { "[运行] 运行中" } else { "[停止] 已停止" }
        $botPidStr = if ($botPid) { $botPid } else { "-" }
        $icon = if ($bot.icon) { $bot.icon } else { "[机器]" }
        $desc = if ($bot.description) { $bot.description } else { "-" }
        Write-Output ("$icon $name".PadRight(20) + "$status".PadRight(11) + "$botPidStr".PadRight(8) + "$desc")
    }
}

function Start-Bot($name) {
    $bots = Load-Bots
    if (-not $bots.ContainsKey($name)) {
        Write-Output "Bot '$name' 不存在"
        return
    }

    $botPid = Get-BotPid $name
    if ($botPid) {
        Write-Output "Bot '$name' 已在运行 (PID: $botPid)"
        return
    }

    $botDir = Get-BotDir $name
    $bot = $bots[$name]
    $nodeBin = (Get-Command node -ErrorAction SilentlyContinue).Source

    # Write bot-specific config
    $config = @{
        workingDirectory = if ($bot.workingDir) { $bot.workingDir } else { "$env:USERPROFILE\Documents\ClaudeCode" }
        systemPrompt = if ($bot.systemPrompt) { $bot.systemPrompt } else { "" }
        model = if ($bot.model) { $bot.model } else { "" }
    }
    $config | ConvertTo-Json | Out-File -FilePath (Join-Path $botDir "config.json") -Encoding utf8

    $stdoutLog = Join-Path $botDir "logs\stdout.log"
    $stderrLog = Join-Path $botDir "logs\stderr.log"

    Write-Output "启动 Bot '$name'..."

    $env:WCC_DATA_DIR = $botDir
    $proc = Start-Process -FilePath $nodeBin `
        -ArgumentList "$PROJECT_DIR\dist\main.js", "start" `
        -WorkingDirectory $PROJECT_DIR `
        -WindowStyle Hidden `
        -RedirectStandardOutput $stdoutLog `
        -RedirectStandardError $stderrLog `
        -PassThru

    $proc.Id | Out-File -FilePath (Join-Path $botDir "daemon.pid") -NoNewline -Encoding ascii
    Write-Output "Bot '$name' 已启动 (PID: $($proc.Id))"
}

function Stop-Bot($name) {
    $botPid = Get-BotPid $name
    if (-not $botPid) {
        Write-Output "Bot '$name' 未在运行"
        return
    }
    Write-Output "停止 Bot '$name' (PID: $botPid)..."
    Stop-Process -Id $botPid -Force -ErrorAction SilentlyContinue
    Start-Sleep -Seconds 1
    $pidFile = Join-Path (Get-BotDir $name) "daemon.pid"
    if (Test-Path $pidFile) { Remove-Item $pidFile -Force }
    Write-Output "Bot '$name' 已停止"
}

function Start-All {
    $bots = Load-Bots
    foreach ($name in $bots.Keys) { Start-Bot $name }
}

function Stop-All {
    $bots = Load-Bots
    foreach ($name in $bots.Keys) { Stop-Bot $name }
}

function Restart-Bot($name) {
    Stop-Bot $name
    Start-Sleep -Seconds 2
    Start-Bot $name
}

function Config-Bot($name) {
    $bots = Load-Bots
    if (-not $bots.ContainsKey($name)) {
        Write-Output "Bot '$name' 不存在"
        return
    }
    $bot = $bots[$name]

    Write-Output "配置 Bot: $name"
    Write-Output "  当前人设: $($bot.systemPrompt)"
    Write-Output ""
    $desc = Read-Host "  描述 (如: 帮我管电脑)"
    $icon = Read-Host "  图标 Emoji (如: [电脑])"
    $prompt = Read-Host "  系统提示词 (换行用 | 代替)"
    $model = Read-Host "  模型 (留空=默认)"

    if ($desc) { $bot.description = $desc }
    if ($icon) { $bot.icon = $icon }
    if ($prompt) { $bot.systemPrompt = $prompt -replace '\|', "`n" }
    if ($model) { $bot.model = $model }

    $bots[$name] = $bot
    Save-Bots $bots
    Write-Output "Bot '$name' 配置已更新"
    Write-Output "  重启后生效: bots.ps1 restart $name"
}

function Delete-Bot($name) {
    $bots = Load-Bots
    if (-not $bots.ContainsKey($name)) {
        Write-Output "Bot '$name' 不存在"
        return
    }
    Stop-Bot $name
    $botDir = Get-BotDir $name
    Remove-Item $botDir -Recurse -Force -ErrorAction SilentlyContinue
    $bots.Remove($name)
    Save-Bots $bots
    Write-Output "Bot '$name' 已删除"
}

# ── Main dispatcher ──────────────────────────────────────────────────────────

$command = $args[0]
$botName = if ($args.Count -ge 2) { $args[1] } else { "" }

switch ($command) {
    "create"  {
        if (-not $botName) { Write-Output "用法: bots.ps1 create [名称]"; return }
        Create-Bot $botName
    }
    "list"    { Show-List }
    "start"   {
        if ($botName -eq "all") { Start-All }
        elseif (-not $botName) { Write-Output "用法: bots.ps1 start [名称|all]"; return }
        else { Start-Bot $botName }
    }
    "stop"    {
        if ($botName -eq "all") { Stop-All }
        elseif (-not $botName) { Write-Output "用法: bots.ps1 stop [名称|all]"; return }
        else { Stop-Bot $botName }
    }
    "restart" {
        if (-not $botName) { Write-Output "用法: bots.ps1 restart [名称]"; return }
        Restart-Bot $botName
    }
    "config"  {
        if (-not $botName) { Write-Output "用法: bots.ps1 config [名称]"; return }
        Config-Bot $botName
    }
    "delete"  {
        if (-not $botName) { Write-Output "用法: bots.ps1 delete [名称]"; return }
        Delete-Bot $botName
    }
    default {
        Write-Output ""
        Write-Output "[机器] 多机器人管理"
        Write-Output "──────────────────────────────────────"
        Write-Output "  create  [名称]     创建新机器人（扫码绑定新微信）"
        Write-Output "  list                列出所有机器人"
        Write-Output "  start   [名称|all]  启动机器人"
        Write-Output "  stop    [名称|all]  停止机器人"
        Write-Output "  restart [名称]      重启机器人"
        Write-Output "  config  [名称]      配置人设/提示词/模型"
        Write-Output "  delete  [名称]      删除机器人"
        Write-Output ""
        Write-Output "示例:"
        Write-Output "  .\bots.ps1 create 笔记助手"
        Write-Output "  .\bots.ps1 config 笔记助手"
        Write-Output "  .\bots.ps1 start all"
        Write-Output ""
    }
}
