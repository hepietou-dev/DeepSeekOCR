# -*- mode: python ; coding: utf-8 -*-
"""
CPU 引擎打包规格（venv-cpu 环境下运行 PyInstaller）。

引擎需要 paddle（CPU 版）+ paddleocr + paddlex + pymupdf + numpy 等。
模型不在此内置，运行时由 GUI 通过 --models-dir 传入（避免重复）。

产物：dist_engine_cpu\DeepSeekOCR_CPU\DeepSeekOCR_CPU.exe
"""

from pathlib import Path
import importlib.metadata

from PyInstaller.utils.hooks import collect_data_files
from PyInstaller.utils.hooks import collect_dynamic_libs
from PyInstaller.utils.hooks import copy_metadata

ROOT = Path(r"D:/LLM-OCR/DeepSeekOCR_v2")

datas = []
binaries = []

# PaddleX 数据文件
datas += collect_data_files("paddlex")

# 元数据：PaddleX 依赖 + 关键包（只收集当前环境确实存在的）
installed = {
    d.metadata.get("Name")
    for d in importlib.metadata.distributions()
    if d.metadata.get("Name")
}

try:
    import paddlex

    deps = set(paddlex.utils.deps.BASE_DEP_SPECS.keys())
    for dep in sorted(deps):
        if dep in installed:
            try:
                datas += copy_metadata(dep)
            except Exception:
                pass
except Exception:
    pass

for dep in ("paddleocr", "paddlex", "paddle", "paddlepaddle-gpu", "pymupdf", "numpy"):
    if dep in installed:
        try:
            datas += copy_metadata(dep)
        except Exception:
            pass

# Paddle 动态库（CPU 版不含 nvidia）
binaries += collect_dynamic_libs("paddle")

a = Analysis(
    [str(ROOT / "engines" / "entry_cpu.py")],
    pathex=[str(ROOT)],
    binaries=binaries,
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
    name="DeepSeekOCR_CPU",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    console=True,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=True,
    upx_exclude=[],
    name="DeepSeekOCR_CPU",
)
