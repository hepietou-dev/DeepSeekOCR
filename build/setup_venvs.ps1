# -*- coding: utf-8 -*-
# DeepSeek OCR v2.0 - 创建 CPU / GPU 两个独立虚拟环境并安装依赖
# 用法：powershell -ExecutionPolicy Bypass -File build\setup_venvs.ps1

$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot

function New-OCRVenv([string]$name) {
    $venv = Join-Path $Root $name
    $venvPy = Join-Path $venv "Scripts\python.exe"
    if (-not (Test-Path $venvPy)) {
        Write-Host "[+] 创建虚拟环境 $name ..."
        python -m venv $venv
    } else {
        Write-Host "[+] 复用已存在的虚拟环境 $name"
    }
    & $venvPy -m pip install --upgrade pip | Out-Host
    return $venvPy
}

# ------------------------------------------------------------
# 1) GPU 环境：官方 paddlepaddle-gpu 3.3.1 @ cu129
#    实测单 wheel 覆盖 sm_75/80/86/89/120 = RTX 20/30/40/50 全系
# ------------------------------------------------------------
$gpuPy = New-OCRVenv "venv-gpu"
Write-Host "[+] 安装 GPU 版 PaddlePaddle（cu129）..."
& $gpuPy -m pip install "paddlepaddle-gpu==3.3.1" `
    -i https://www.paddlepaddle.org.cn/packages/stable/cu129/ | Out-Host
Write-Host "[+] 安装 PaddleOCR / PaddleX / PyMuPDF / PyInstaller..."
& $gpuPy -m pip install "paddleocr==3.7.0" "paddlex==3.7.2" "pymupdf" "pyinstaller" "pillow" | Out-Host

# ------------------------------------------------------------
# 2) CPU 环境：官方 paddlepaddle 3.2.2 @ cpu（集显/无驱动兜底）
#    不能用 3.3.1：它在 CPU 上走 oneDNN + 新执行器会直接崩
#    （ConvertPirAttribute2RuntimeAttribute not support [pir::ArrayAttribute<pir::DoubleAttribute>]），
#    3.2.2 同一模型可正常跑，且 oneDNN 生效（关掉 oneDNN 单页要 2 分钟以上）。
# ------------------------------------------------------------
$cpuPy = New-OCRVenv "venv-cpu"
Write-Host "[+] 安装 CPU 版 PaddlePaddle..."
& $cpuPy -m pip install "paddlepaddle==3.2.2" `
    -i https://www.paddlepaddle.org.cn/packages/stable/cpu/ | Out-Host
Write-Host "[+] 安装 PaddleOCR / PaddleX / PyMuPDF / PyInstaller..."
& $cpuPy -m pip install "paddleocr==3.7.0" "paddlex==3.7.2" "pymupdf" "pyinstaller" "pillow" | Out-Host

Write-Host ""
Write-Host "=============================="
Write-Host " 环境安装完成"
Write-Host "=============================="
& $cpuPy -c "import paddle, paddleocr, pymupdf; print('CPU  : paddle', paddle.__version__, '/ paddleocr', paddleocr.__version__)" 
& $gpuPy -c "import paddle, paddleocr, pymupdf; print('GPU  : paddle', paddle.__version__, '/ paddleocr', paddleocr.__version__, '/ cuda', paddle.is_compiled_with_cuda())"
Write-Host ""
Write-Host "下一步：运行 build\build_all.bat 进行打包。"
