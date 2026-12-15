@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"
title 玩椰 YEEHX · 觅影

rem ── 玩椰 YEEHX · 觅影 —— Windows 双击启动 ──
rem 行为与 mac 版「启动觅影.command」一致：已在运行 → 直接开界面；
rem 没在运行 → 装/查依赖（没变就跳过）→ 后台起服务 → 开窗口/浏览器 → 本窗口自动关闭。
rem 日志在 app\out\app.log；要停止/重启：双击「停止觅影.bat」。原素材全程只读。
rem
rem Python 查找顺序（v2.1.2，用户什么都不用装）：
rem   自带便携版 runtime\python → 系统 py/python（≥3.10）→ 自动下载便携版（国内镜像，
rem   约 21MB，只进觅影自己的文件夹，不碰系统）→ 全失败才打开浏览器引导手动安装

rem ── 1) 找 Python ──
set "PYCMD="
if exist "runtime\python\python.exe" (
  "runtime\python\python.exe" -c "import sys; raise SystemExit(0 if sys.version_info>=(3,10) else 1)" >nul 2>&1
  if not errorlevel 1 set "PYCMD=runtime\python\python.exe"
)
if defined PYCMD goto HAVEPY
py -3 -c "import sys; raise SystemExit(0 if sys.version_info>=(3,10) else 1)" >nul 2>&1
if not errorlevel 1 set "PYCMD=py -3"
if defined PYCMD goto HAVEPY
python -c "import sys; raise SystemExit(0 if sys.version_info>=(3,10) else 1)" >nul 2>&1
if not errorlevel 1 set "PYCMD=python"
if defined PYCMD goto HAVEPY

rem ── 1b) 没有就自动下载便携版；固定 SHA-256 不匹配则绝不解压执行 ──
echo 没找到 Python —— 自动下载便携版（约 21MB，只装进觅影自己的文件夹，不碰你的系统）…
echo 进度条不动也别关：镜像偶尔慢几秒。
if not exist "runtime" mkdir runtime
set "PBS_FILE=cpython-3.12.13+20260623-x86_64-pc-windows-msvc-install_only_stripped.tar.gz"
set "PBS_URL=https://registry.npmmirror.com/-/binary/python-build-standalone/20260623/%PBS_FILE%"
set "PBS_SHA256="
if not exist "runtime-checksums.sha256" goto NOCHECKSUM
for /f "tokens=1,2" %%H in ('findstr /r /c:" %PBS_FILE%$" "runtime-checksums.sha256"') do set "PBS_SHA256=%%H"
if not defined PBS_SHA256 goto NOCHECKSUM
powershell -NoProfile -Command "$ProgressPreference='SilentlyContinue'; try { Invoke-WebRequest -Uri '%PBS_URL%' -OutFile 'runtime\pbs.tar.gz' -TimeoutSec 300 } catch { exit 1 }"
if errorlevel 1 goto NOPYTHON
powershell -NoProfile -Command "$actual=(Get-FileHash -Algorithm SHA256 'runtime\pbs.tar.gz').Hash.ToLowerInvariant(); if ($actual -ne '%PBS_SHA256%') { Write-Host ('SHA-256 不一致：' + $actual); exit 1 }"
if errorlevel 1 goto BADCHECKSUM
tar -xzf "runtime\pbs.tar.gz" -C "runtime"
if errorlevel 1 goto NOPYTHON
del "runtime\pbs.tar.gz" >nul 2>&1
"runtime\python\python.exe" -c "import sys; raise SystemExit(0 if sys.version_info>=(3,10) else 1)" >nul 2>&1
if errorlevel 1 goto NOPYTHON
set "PYCMD=runtime\python\python.exe"
echo 便携版 Python 就绪。
:HAVEPY

rem ── 2) 虚拟环境（只建一次；坏了自动重建——比如整个文件夹被手动挪过位置） ──
if not exist ".venv\Scripts\python.exe" goto MAKEVENV
".venv\Scripts\python.exe" -c "import sys" >nul 2>&1
if not errorlevel 1 goto HAVEVENV
echo 检测到虚拟环境失效（文件夹挪过位置？），自动重建…
rmdir /s /q ".venv" >nul 2>&1
:MAKEVENV
echo 首次运行：创建虚拟环境…
%PYCMD% -m venv .venv
if errorlevel 1 goto VENVFAIL
:HAVEVENV

rem ── 3) 其余交给 winlaunch.py（装依赖/清残留/启动/开浏览器）──
".venv\Scripts\python.exe" winlaunch.py %*
if errorlevel 1 goto FAIL
exit /b 0

:NOPYTHON
echo.
echo 自动下载没成功（网络问题或文件不完整）。手动装一次也很快：
echo   即将打开 Python 官方下载页 —— 下载后双击安装，
echo   安装第一屏务必勾选 "Add python.exe to PATH"。
echo 装好后请再双击一次本文件。
start https://www.python.org/downloads/windows/
pause
exit /b 1

:NOCHECKSUM
echo.
echo 安全校验清单缺失或无此机型：%PBS_FILE%
echo 为防止安装来源不明的运行时，已停止自动下载。
start https://www.python.org/downloads/windows/
pause
exit /b 1

:BADCHECKSUM
del "runtime\pbs.tar.gz" >nul 2>&1
echo.
echo 下载文件未通过固定 SHA-256 校验，已删除且不会安装。
echo 这可能是镜像同步异常或下载被篡改。请从 Python 官网手动安装。
start https://www.python.org/downloads/windows/
pause
exit /b 1

:VENVFAIL
echo.
echo 创建虚拟环境失败，请把上面的报错截图发给玩椰。
pause
exit /b 1

:FAIL
echo.
pause
exit /b 1
