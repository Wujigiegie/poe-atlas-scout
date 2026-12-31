@echo off
chcp 65001 >nul
title 舆图兵营侦察 - 调试
cd /d "%~dp0"

set "PY=D:\Tools\PoePixelSentinel\runtime\python\python.exe"
if not exist "%PY%" set "PY=python"

echo 使用解释器：%PY%
"%PY%" "poe_atlas_scout.py" %*
echo.
echo ---- 进程已退出（退出码 %ERRORLEVEL%）----
pause
