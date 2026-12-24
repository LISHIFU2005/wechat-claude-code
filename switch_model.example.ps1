# 把 Claude Code 切到某个 Anthropic 兼容供应商（模板）
# 用法：复制本文件，把 <YOUR_API_KEY> 等占位符换成自己的值再运行
$ErrorActionPreference = 'Stop'
$token   = '<YOUR_API_KEY>'
$baseUrl = '<https://your-provider.example/api/anthropic>'
$model   = '<your-model-name>'

$pairs = @{
    ANTHROPIC_BASE_URL                  = $baseUrl
    ANTHROPIC_AUTH_TOKEN                = $token
    ANTHROPIC_MODEL                     = $model
    ANTHROPIC_DEFAULT_OPUS_MODEL        = $model
    ANTHROPIC_DEFAULT_OPUS_MODEL_NAME   = $model
    ANTHROPIC_DEFAULT_SONNET_MODEL      = $model
    ANTHROPIC_DEFAULT_SONNET_MODEL_NAME = $model
    ANTHROPIC_DEFAULT_FABLE_MODEL       = $model
    ANTHROPIC_DEFAULT_FABLE_MODEL_NAME  = $model
    ANTHROPIC_DEFAULT_HAIKU_MODEL       = $model
    CLAUDE_CODE_SUBAGENT_MODEL          = $model
}
# 1) ~/.claude/settings.json 的 env 块（建议先备份！）
$settingsPath = Join-Path $env:USERPROFILE '.claude\settings.json'
$raw = Get-Content -Path $settingsPath -Raw -Encoding UTF8
foreach ($k in $pairs.Keys) {
    $pattern = '("' + [regex]::Escape($k) + '"\s*:\s*")[^"]*(")'
    $raw = [regex]::Replace($raw, $pattern, '${1}' + $pairs[$k] + '${2}')
}
[System.IO.File]::WriteAllText($settingsPath, $raw, (New-Object System.Text.UTF8Encoding($false)))
# 2) Windows 用户环境变量
foreach ($k in $pairs.Keys) { [Environment]::SetEnvironmentVariable($k, $pairs[$k], 'User') }
Write-Output "Switched to $baseUrl / $model - restart the bridge to take effect."