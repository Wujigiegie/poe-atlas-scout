# -*- mode: python ; coding: utf-8 -*-
# 舆图兵营侦察 0.4.1.0 —— 打包配置（与《流放之路·像素哨兵》同一套做法：onefile、无控制台、UPX、带图标与版本信息）
from PyInstaller.utils.hooks import collect_all

SRC = 'D:/Tools/PoeAtlasScout/poe_atlas_scout.py'
ICON = 'D:/Tools/PoeAtlasScout/assets/app.ico'

datas = [('D:/Tools/PoeAtlasScout/assets', 'assets')]      # 图标 + 光圈模板 template_badge.png
binaries = []
hiddenimports = ['pynput.keyboard._win32', 'pynput.mouse._win32', 'PIL._tkinter_finder',
                 'PIL.ImageGrab', 'numpy', 'quickgrid_page']
tmp_ret = collect_all('customtkinter')
datas += tmp_ret[0]; binaries += tmp_ret[1]; hiddenimports += tmp_ret[2]


a = Analysis(
    [SRC],
    pathex=[],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name='舆图兵营侦察',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    version='D:/Tools/PoeAtlasScout/version_info.txt',
    icon=[ICON],
)
