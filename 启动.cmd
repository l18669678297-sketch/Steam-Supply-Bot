@echo off
chcp 936 >nul 2>&1
rem ============================================================
rem  Steam Supply Bot - 网页控制台启动器
rem
rem  双击本文件：
rem    * 第一次：自动创建虚拟环境、安装依赖（1-3 分钟，仅此一次）
rem    * 以后每次：后台启动服务（无控制台窗口），自动打开浏览器
rem
rem  所有操作都在网页里：http://127.0.0.1:8800
rem    账号绑定 / 平台 API / 采集 / 回测 / 选品 / 执行 / 库存 / 设置
rem
rem  停止服务：双击 停止.cmd
rem  换端口：  set WEB_PORT=8801  然后重新双击
rem ============================================================
setlocal EnableExtensions
cd /d "%~dp0"

set "PY=.venv\Scripts\python.exe"
set "PYW=.venv\Scripts\pythonw.exe"

if exist "%PY%" goto :launch

rem ---------- 首次安装（需要控制台窗口）----------
echo.
echo  ============================================================
echo    首次运行 - 准备运行环境（1-3 分钟）
echo    只有这一次会用到控制台窗口
echo  ============================================================
echo.

set "BASEPY="
for %%V in (3.13 3.12 3.11) do (
  if not defined BASEPY (
    py -%%V -c "import sys" >nul 2>&1 && set "BASEPY=py -%%V"
  )
)
if not defined BASEPY (
  where py >nul 2>&1 && set "BASEPY=py -3"
)
if not defined BASEPY (
  where python >nul 2>&1 && set "BASEPY=python"
)
if not defined BASEPY (
  echo  [错误] 没找到 Python。
  echo.
  echo         请先安装 Python 3.11 / 3.12 / 3.13：
  echo           https://www.python.org/downloads/
  echo         安装时记得勾选 "Add python.exe to PATH"
  echo.
  pause
  exit /b 1
)

echo  [准备] 使用: %BASEPY%
%BASEPY% -m venv .venv
if not exist "%PY%" (
  echo  [错误] 虚拟环境创建失败。
  pause
  exit /b 1
)

echo  [准备] 安装依赖（这一步最慢，请耐心等）...
"%PY%" -m pip install --upgrade pip --quiet
"%PY%" -m pip install -r requirements.txt --quiet
if errorlevel 1 (
  echo.
  echo  [错误] 依赖安装失败。上面有具体报错。
  echo         可以手动重试：%PY% -m pip install -r requirements.txt
  echo.
  pause
  exit /b 1
)
echo  [准备] 完成。
echo.

rem ---------- 后台启动，无窗口 ----------
:launch
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"
start "" "%PYW%" web_run.py
exit /b 0
