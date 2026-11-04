# -*- mode: python ; coding: utf-8 -*-
"""
NVIDIA GPU 引擎打包规格（venv-gpu 环境下运行 PyInstaller）。

上次构建的 GPU 引擎只收集了 PaddleX 的 BASE_DEP_SPECS 元数据，漏掉了
paddlex[ocr] 的附加依赖，导致运行时 require_extra("ocr") 直接失败。
本规格显式收集：
  - paddlex / paddleocr 的全部子模块
  - 全部运行时发行包的 METADATA（.dist-info）
  - OCR / OCR-core 的第三方依赖
  - Paddle 的 CUDA/cuDNN 动态库

产物：output\\build\\gpu_dist\\DeepSeekOCR_GPU\\DeepSeekOCR_GPU.exe
"""

from pathlib import Path
import importlib.metadata

from PyInstaller.utils.hooks import (
    collect_data_files,
    collect_dynamic_libs,
    collect_submodules,
    copy_metadata,
)

ROOT = Path(r"D:/LLM-OCR/DeepSeekOCR_v2")

datas = []
binaries = []

# PaddleX / PaddleOCR 的配置、字典、模板等数据文件
datas += collect_data_files("paddlex")
datas += collect_data_files("paddleocr")

# 复制全部运行时依赖的元数据。PaddleX 通过 importlib.metadata 判断
# paddlex[ocr] 是否可用，缺少任何一个 .dist-info 都会抛 DependencyError。
SKIP_METADATA = {
    "pyinstaller", "pyinstaller-hooks-contrib", "pip", "setuptools",
    "wheel", "altgraph", "pefile", "pywin32-ctypes", "pyinstaller-hooks",
}
for dist in importlib.metadata.distributions():
    name = dist.metadata.get("Name")
    if not name or name.lower() in SKIP_METADATA:
        continue
    try:
        datas += copy_metadata(name)
    except Exception:
        pass

# 显式列出 PaddleX OCR 需要的第三方包，防止动态导入被漏掉
extra_modules = [
    "imagesize", "einops", "ftfy", "jinja2", "openpyxl", "premailer",
    "cssselect", "encutils", "et_xmlfile", "requests", "urllib3",
    "certifi", "idna", "charset_normalizer", "six", "typing_extensions",
    "tqdm", "aistudio_sdk", "huggingface_hub", "modelscope",
    "modelscope_hub", "fsspec", "hf_xet", "cloudpickle", "joblib",
    "threadpoolctl", "psutil", "safetensors",
]

hiddenimports = []
hiddenimports += collect_submodules("paddlex")
hiddenimports += collect_submodules("paddleocr")
hiddenimports += extra_modules

# Paddle GPU + NVIDIA CUDA/cuDNN 运行库
binaries += collect_dynamic_libs("paddle")
binaries += collect_dynamic_libs("nvidia")

a = Analysis(
    [str(ROOT / "engines" / "entry_gpu.py")],
    pathex=[str(ROOT)],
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
    [],
    exclude_binaries=True,
    name="DeepSeekOCR_GPU",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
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
    upx=False,
    upx_exclude=[],
    name="DeepSeekOCR_GPU",
)
