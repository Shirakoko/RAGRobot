@echo off
chcp 65001 >nul
cd /d "%~dp0"

echo ==========================================
echo  飞书 RAG 机器人 · 启动
echo ==========================================

if not exist ".venv\Scripts\python.exe" (
    echo [错误] 虚拟环境不存在，请先运行 构建知识库.bat
    pause
    exit /b 1
)

call .venv\Scripts\activate.bat
python bot.py
set "RAG_BOT_EXIT=%ERRORLEVEL%"
pause
exit /b %RAG_BOT_EXIT%
