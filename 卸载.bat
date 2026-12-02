@echo off
chcp 65001 >nul
title CS2 账号管理器 - 卸载
cd /d "%~dp0"
for %%i in ("%~dp0.") do set "APPDIR=%%~fi"

echo.
echo   即将移除：%APPDIR%
echo   包含程序本体、备份记录（backups）与导出包（exports）。
echo   被移除的内容会放入回收站，可从回收站还原。
echo.
echo   注意：本操作不会改动 Steam 与 CS2 的任何设置文件。
echo.
choice /c YN /m "确认移除"
if errorlevel 2 exit /b 0

set "PID="
if exist "%~dp0logs\server.pid" set /p PID=<"%~dp0logs\server.pid"
if not defined PID goto cleanup
taskkill /PID %PID% /F >nul 2>&1

:cleanup
cd /d "%TEMP%"
start "" /min powershell -NoProfile -Command "Start-Sleep -Seconds 2; Add-Type -AssemblyName Microsoft.VisualBasic; [Microsoft.VisualBasic.FileIO.FileSystem]::DeleteDirectory('%APPDIR%', 'OnlyErrorDialogs', 'SendToRecycleBin')"
exit /b 0
