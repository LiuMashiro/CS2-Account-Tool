@echo off
chcp 65001 >nul
title CS2 账号管理器 - 停止
cd /d "%~dp0"

if not exist "%~dp0logs\server.pid" goto notrunning
set /p PID=<"%~dp0logs\server.pid"
if "%PID%"=="" goto notrunning
taskkill /PID %PID% /F >nul 2>&1
if exist "%~dp0logs\server.pid" del /q "%~dp0logs\server.pid" >nul 2>&1
echo 已停止本地服务。
exit /b 0

:notrunning
echo 未发现正在运行的服务。
exit /b 0
