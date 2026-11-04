# -*- mode: python ; coding: utf-8 -*-
"""
DeepSeekOCR 图形界面（GUI）打包规格。

GUI 只负责界面与引擎调度，本身不 import paddle，因此本规格仅内置：
  - Python 运行时 + tkinter
  - src 包（pdf_quality 等纯 Python 模块）
  - models 目录（PaddleOCR 模型，作为唯一副本，运行时由 GUI 传给引擎子进程）

产物：dist_gui\DeepSeekOCR\DeepSeekOCR.exe
"""

from pathlib import Path

ROOT = Path(r"D:/LLM-OCR/DeepSeekOCR_v2")

datas = [
    (str(ROOT / "models"), "models"),
    (str(ROOT / "app" / "assets"), "assets"),
]

a = Analysis(
    [str(ROOT / "app" / "ocr_gui.py")],
    pathex=[str(ROOT)],
    binaries=[],
    datas=datas,
    hiddenimports=[],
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
    [],
    exclude_binaries=True,
    name="DeepSeekOCR",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    uac_admin=False,
    version=str(ROOT / "build" / "version_info.txt"),
    icon=str(ROOT / "app" / "assets" / "app.ico"),
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="DeepSeekOCR",
)
