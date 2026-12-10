@echo off
setlocal
chcp 65001 >nul
cd /d "%~dp0.." || exit /b 1

echo ==========================================
echo  飞书 RAG 机器人 · 启动
echo ==========================================

if not exist ".venv\Scripts\python.exe" (
    echo [错误] 虚拟环境不存在，请先运行 tools\初始化环境.bat
    pause
    exit /b 1
)

".venv\Scripts\python.exe" bot.py
set "RAG_BOT_EXIT=%ERRORLEVEL%"
pause
exit /b %RAG_BOT_EXIT%
