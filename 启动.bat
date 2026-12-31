@echo off
chcp 65001 >nul
cd /d "%~dp0"

set "PYW=D:\Tools\PoePixelSentinel\runtime\python\pythonw.exe"
if exist "%PYW%" (
    start "" "%PYW%" "poe_atlas_scout.py" %*
    exit /b
)

set "PY=D:\Tools\PoePixelSentinel\runtime\python\python.exe"
if not exist "%PY%" set "PY=pythonw"
start "" "%PY%" "poe_atlas_scout.py" %*
