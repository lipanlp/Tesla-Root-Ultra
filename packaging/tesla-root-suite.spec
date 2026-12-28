# -*- mode: python ; coding: utf-8 -*-
# Tesla Root Suite · PyInstaller spec 骨架（onedir）。未在本机构建验证，见 packaging/README.md。
from pathlib import Path

ROOT = Path(SPECPATH).resolve().parent

a = Analysis(
    [str(ROOT / "app.py")],
    pathex=[str(ROOT)],
    binaries=[],
    datas=[
        (str(ROOT / "ui"), "ui"),
        (str(ROOT / "car"), "car"),
        (str(ROOT / "rootssh"), "rootssh"),
    ],
    hiddenimports=[
        "patches", "patches.transport", "patches.mcu_sentry", "patches.qtcar_locator",
        "patches.lib_groups", "patches.sr_enhance",
        "car_kit", "rootssh_kit", "rootssh_ops", "usb_core", "helper", "runtime_paths",
    ],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["tkinter"],
    noarchive=False,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="TeslaRootSuite",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=True,          # 保留终端窗口用于显示地址与日志；如需纯 GUI 改为 False 并自行处理日志
    disable_windowed_traceback=False,
)
coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    name="TeslaRootSuite",
)
