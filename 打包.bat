@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo 正在打包 舆图兵营侦察 …（onefile / 无控制台 / UPX / 图标+版本信息）
"D:\Tools\PoePixelSentinel\runtime\python\python.exe" -m PyInstaller --noconfirm --clean PoeAtlasScout.spec
echo.
if exist "dist\舆图兵营侦察.exe" (
  echo 完成，产物在 dist\舆图兵营侦察.exe
) else (
  echo 打包失败，看上面的报错
)
pause
