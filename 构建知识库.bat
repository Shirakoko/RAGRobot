@echo off
setlocal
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

if "%RAG_BUILD_EXIT%"=="0" goto ask_upload
if not "%RAG_BUILD_EXIT%"=="2" goto done
echo [注意] 本次有来源跳过，新索引不保留这些来源的旧内容。请确认上方摘要后再决定是否上传。

:ask_upload
echo.
choice /C YN /N /M "是否把本次知识库上传到云服务器？[Y/N] "
if not "%ERRORLEVEL%"=="1" goto done
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0deploy\upload_knowledge.ps1"
if errorlevel 1 (
    echo [上传失败] 本机知识库已构建，云端更新未确认，请查看上方提示。
    set "RAG_BUILD_EXIT=3"
)

:done
echo.
pause
exit /b %RAG_BUILD_EXIT%
