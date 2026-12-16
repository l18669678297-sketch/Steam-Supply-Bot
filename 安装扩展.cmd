@echo off
chcp 936 >nul 2>&1
title 安装浏览器扩展 - Steam Supply Bot
rem ============================================================
rem  安装「Steam Supply Bot 桥接」浏览器扩展
rem
rem  注意：本脚本**不会**尝试打开 chrome://extensions/ ——
rem        命令行打不开这种页面，会弹出「获取打开此 chrome 链接的应用」。
rem        地址栏那一步请手动输入（见下面的步骤 1）。
rem
rem  另外：cmd 里 > 是重定向符，本文件所有箭头都写成全角 →。
rem ============================================================
setlocal EnableExtensions
cd /d "%~dp0"
cls

if not exist "extension\manifest.json" (
  echo.
  echo  [错误] 找不到 extension\manifest.json
  echo         请把本文件放在项目根目录下运行。
  echo.
  pause
  exit /b 1
)

echo.
echo  ============================================================
echo    安装浏览器扩展
echo  ============================================================
echo.
echo   扩展文件夹已经帮你打开（路径也复制到剪贴板了）。
echo.
echo   请按顺序操作，一共 4 步：
echo.
echo     1. 在浏览器地址栏输入下面这行，回车
echo.
echo          chrome://extensions/          [Chrome]
echo          edge://extensions/            [Edge]
echo.
echo     2. 页面右上角，打开「开发者模式」开关
echo.
echo     3. 点左上角「加载已解压的扩展程序」，
echo        选中这个文件夹（对话框里直接 Ctrl+V 粘贴路径）：
echo.
echo          %CD%\extension
echo.
echo     4. 在工具栏把扩展固定出来（拼图图标 → 图钉），
echo        点扩展图标，再点「绑定到供货机器人」
echo.
echo  ------------------------------------------------------------
echo   装好后回到这个窗口按任意键，我检查一下本地服务状态。
echo  ------------------------------------------------------------
echo.

rem 路径放进剪贴板（这里的 > 是合法输出重定向）
>"%TEMP%\ext_path.txt" echo %CD%\extension
type "%TEMP%\ext_path.txt" | clip >nul 2>&1
del /q "%TEMP%\ext_path.txt" >nul 2>&1

echo  [打开] 扩展文件夹...
start "" explorer.exe "%CD%\extension"

pause >nul

echo.
echo  正在检查本地服务 ...
powershell -NoProfile -ExecutionPolicy Bypass -Command "try{ $r=Invoke-RestMethod 'http://127.0.0.1:8800/api/health' -TimeoutSec 4; Write-Host ('   服务正常  (模式: ' + $(if($r.dry_run){'DRY_RUN 只算不下单'}else{'LIVE 真实下单'}) + ')') }catch{ Write-Host '   服务没启动 — 先双击 启动.cmd，再回来点扩展图标' }"

echo.
echo  ============================================================
echo   装好了。点浏览器工具栏上的扩展图标，再点「绑定到供货机器人」。
echo  ============================================================
echo.
echo  按任意键关闭本窗口。
pause >nul
exit /b 0
