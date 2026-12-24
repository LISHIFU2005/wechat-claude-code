param([switch]$NoBrowser)

$ErrorActionPreference = 'SilentlyContinue'
$scriptDir = Split-Path -Parent $PSCommandPath
$server = Join-Path $scriptDir 'server.py'

$python = $null
foreach ($candidate in @('python.exe', 'py.exe', 'D:\Python312\python.exe')) {
    $cmd = Get-Command $candidate -ErrorAction SilentlyContinue
    if ($cmd) { $python = $cmd.Source; break }
    if (Test-Path $candidate) { $python = $candidate; break }
}

if (-not $python) { exit 1 }

$args = if ((Split-Path -Leaf $python) -ieq 'py.exe') { @('-3.12', $server, '18765') } else { @($server, '18765') }
Start-Process -FilePath $python -ArgumentList $args -WindowStyle Hidden
Start-Sleep -Seconds 2

if (-not $NoBrowser) {
    Start-Process 'http://127.0.0.1:18765/login.html'
}
