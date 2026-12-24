@echo off
echo 🤖 启动 Claude Code 微信桥接 · 仪表盘
echo    仪表盘地址: http://127.0.0.1:18765
start http://127.0.0.1:18765
start "" /b python.exe "%~dp0server.py" 18765
