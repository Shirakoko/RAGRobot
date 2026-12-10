@echo off
setlocal
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0deploy\upload_python.ps1" %*
set "RAG_UPLOAD_EXIT=%ERRORLEVEL%"
echo.
pause
exit /b %RAG_UPLOAD_EXIT%
