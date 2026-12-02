@echo off
chcp 65001 >nul
title CS2 账号管理器
cd /d "%~dp0"

python -c "import sys;sys.exit(0 if sys.version_info>=(3,8) else 1)" >nul 2>&1
if errorlevel 1 goto nopython

if not exist "%~dp0logs" mkdir "%~dp0logs"
start "CS2 账号管理器" /min python "%~dp0server.py"
exit /b 0

:nopython
echo.
echo   未检测到可用的 Python 3。
echo   请安装 Python 3.8 或更高版本，安装时勾选 Add python.exe to PATH。
echo   下载地址：https://www.python.org/downloads/
echo.
pause
exit /b 1
