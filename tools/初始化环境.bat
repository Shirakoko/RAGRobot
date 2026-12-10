@echo off
setlocal
chcp 65001 >nul
cd /d "%~dp0.." || exit /b 1

if /i "%~1"=="--shortcut-only" goto shortcut
if exist ".venv\Scripts\python.exe" goto dependencies
echo 正在创建虚拟环境...
python.exe -m venv .venv
if errorlevel 1 goto failed

:dependencies
echo 正在安装项目依赖...
".venv\Scripts\python.exe" -m pip install -r requirements.txt
if errorlevel 1 goto failed

:shortcut
powershell.exe -NoProfile -NonInteractive -ExecutionPolicy Bypass -File "%~dp0..\deploy\create_manager_shortcut.ps1"
if errorlevel 1 goto failed
echo 已就绪，请双击项目根目录的「机器人管理」快捷方式。
pause
exit /b 0

:failed
echo [错误] 初始化未完成，请查看上方提示。首次使用请先安装 Python 3.10+。
pause
exit /b 1
