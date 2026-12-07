@echo off
chcp 65001 >nul
cd /d "%~dp0"

echo ==========================================
echo  飞书 RAG 机器人 · 构建知识库
echo ==========================================

where python >nul 2>&1
if errorlevel 1 (
    echo [错误] 未找到 python，请先安装 Python 3.10+
    pause
    exit /b 1
)

if not exist ".venv\Scripts\python.exe" (
    echo 正在创建虚拟环境...
    python -m venv .venv
)

echo 激活虚拟环境...
call .venv\Scripts\activate.bat

echo 安装/更新依赖...
pip install -r requirements.txt -q
if errorlevel 1 (
    pause
    exit /b 1
)

echo.
echo 构建知识库...
python build_knowledge.py %*
set "RAG_BUILD_EXIT=%ERRORLEVEL%"

echo.
pause
exit /b %RAG_BUILD_EXIT%
