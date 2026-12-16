@echo off
chcp 936 >nul 2>&1
rem ============================================================
rem  停止 Steam Supply Bot 网页服务
rem  先试着优雅关闭（走 /api/console/shutdown），
rem  不行再按 data\.web.pid 里的进程号强杀。
rem ============================================================
setlocal EnableExtensions
cd /d "%~dp0"

set "PORT=8800"
if defined WEB_PORT set "PORT=%WEB_PORT%"

echo.
echo  正在停止 127.0.0.1:%PORT% 上的服务 ...
echo.

powershell -NoProfile -ExecutionPolicy Bypass -Command ^
  "$ErrorActionPreference='SilentlyContinue';" ^
  "$port=%PORT%;" ^
  "try{ Invoke-RestMethod -Method Post -Uri ('http://127.0.0.1:'+$port+'/api/console/shutdown') -TimeoutSec 4 | Out-Null; Write-Host '  已发送优雅关闭请求' }" ^
  "catch{ Write-Host '  服务没响应（可能本来就没开）' };" ^
  "Start-Sleep -Milliseconds 1200;" ^
  "$pidFile='data\.web.pid';" ^
  "if(Test-Path $pidFile){ $p=(Get-Content $pidFile -Raw).Trim(); if($p){ try{ Stop-Process -Id ([int]$p) -Force -ErrorAction Stop; Write-Host ('  已结束进程 '+$p) }catch{} }; Remove-Item $pidFile -Force -ErrorAction SilentlyContinue }"

if exist "data\.web.pid" del /q "data\.web.pid" >nul 2>&1

echo.
echo  完成，可以关掉这个窗口了。
echo.
ping -n 3 127.0.0.1 >nul 2>&1
exit /b 0
