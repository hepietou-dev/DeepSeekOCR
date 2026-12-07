@echo off
setlocal EnableExtensions

rem ================================================================
rem  DeepSeek OCR v2.0 - 全量构建
rem  GUI + CPU 引擎 + GPU 引擎（cu129，覆盖 20/30/40/50 系）+ Inno Setup
rem ================================================================

for %%I in ("%~dp0..") do set "ROOT=%%~fI\"
cd /d "%ROOT%"

set "CPU_PY=%ROOT%venv-cpu\Scripts\python.exe"
set "GPU_PY=%ROOT%venv-gpu\Scripts\python.exe"

set "GUI_SPEC=%ROOT%build\DeepSeekOCR_GUI.spec"
set "CPU_SPEC=%ROOT%build\DeepSeekOCR_CPU.spec"
set "GPU_SPEC=%ROOT%build\DeepSeekOCR_GPU.spec"

set "GUI_DIST=%ROOT%output\dist_gui"
set "CPU_DIST=%ROOT%output\dist_engine_cpu"
set "GPU_DIST=%ROOT%output\dist_engine_gpu"

set "GUI_BUILD=%ROOT%output\build_gui"
set "CPU_BUILD=%ROOT%output\build_engine_cpu"
set "GPU_BUILD=%ROOT%output\build_engine_gpu"

set "FINAL_DIST=%ROOT%output\dist\DeepSeekOCR"

echo ================================================================
echo  DeepSeek OCR v2.0 - Full Build
echo ================================================================
echo.

rem ================================================================
echo [0/6] 检查构建环境...
rem ================================================================

if not exist "%CPU_PY%" (
    echo ERROR: 缺少 CPU 环境：%CPU_PY%
    echo        请先运行：powershell -ExecutionPolicy Bypass -File "%ROOT%build\setup_venvs.ps1"
    goto :failed
)
if not exist "%GPU_PY%" (
    echo ERROR: 缺少 GPU 环境：%GPU_PY%
    echo        请先运行：powershell -ExecutionPolicy Bypass -File "%ROOT%build\setup_venvs.ps1"
    goto :failed
)
if not exist "%ROOT%models\PP-OCRv5_server_det" (
    echo ERROR: 缺少检测模型 models\PP-OCRv5_server_det
    goto :failed
)
if not exist "%ROOT%models\PP-OCRv5_server_rec" (
    echo ERROR: 缺少识别模型 models\PP-OCRv5_server_rec
    goto :failed
)

echo 环境检查 OK。
echo.

rem ================================================================
echo [1/6] 清理临时构建目录...
rem ================================================================

if exist "%GUI_DIST%" rmdir /s /q "%GUI_DIST%"
if exist "%GUI_BUILD%" rmdir /s /q "%GUI_BUILD%"
if exist "%CPU_DIST%" rmdir /s /q "%CPU_DIST%"
if exist "%CPU_BUILD%" rmdir /s /q "%CPU_BUILD%"
if exist "%GPU_DIST%" rmdir /s /q "%GPU_DIST%"
if exist "%GPU_BUILD%" rmdir /s /q "%GPU_BUILD%"

echo 清理 OK。
echo.

rem ================================================================
echo [2/6] 构建 CPU 引擎...
rem ================================================================
"%CPU_PY%" -m PyInstaller "%CPU_SPEC%" --noconfirm --clean ^
    --distpath "%CPU_DIST%" --workpath "%CPU_BUILD%"
if errorlevel 1 goto :failed
if not exist "%CPU_DIST%\DeepSeekOCR_CPU\DeepSeekOCR_CPU.exe" goto :missing
echo CPU 引擎构建 OK。
echo.

rem ================================================================
echo [3/6] 构建 GPU 引擎（cu129，20/30/40/50 系）...
rem ================================================================
"%GPU_PY%" -m PyInstaller "%GPU_SPEC%" --noconfirm --clean ^
    --distpath "%GPU_DIST%" --workpath "%GPU_BUILD%"
if errorlevel 1 goto :failed
if not exist "%GPU_DIST%\DeepSeekOCR_GPU\DeepSeekOCR_GPU.exe" goto :missing
echo GPU 引擎构建 OK。
echo.

rem ================================================================
echo [4/6] 构建图形界面 GUI...
rem ================================================================
"%CPU_PY%" -m PyInstaller "%GUI_SPEC%" --noconfirm --clean ^
    --distpath "%GUI_DIST%" --workpath "%GUI_BUILD%"
if errorlevel 1 goto :failed
if not exist "%GUI_DIST%\DeepSeekOCR\DeepSeekOCR.exe" goto :missing
echo GUI 构建 OK。
echo.

rem ================================================================
echo [5/6] 组装最终发行目录...
rem ================================================================

if exist "%FINAL_DIST%" rmdir /s /q "%FINAL_DIST%"

xcopy "%GUI_DIST%\DeepSeekOCR" "%FINAL_DIST%" /E /I /H /Y >nul
if errorlevel 1 (
    echo ERROR: 复制 GUI 失败。
    goto :failed
)

xcopy "%CPU_DIST%\DeepSeekOCR_CPU" "%FINAL_DIST%\_internal\engine_cpu" /E /I /H /Y >nul
if errorlevel 1 goto :failed

xcopy "%GPU_DIST%\DeepSeekOCR_GPU" "%FINAL_DIST%\_internal\engine_gpu" /E /I /H /Y >nul
if errorlevel 1 goto :failed

if not exist "%FINAL_DIST%\DeepSeekOCR.exe" (
    echo ERROR: 最终 GUI 主程序缺失。
    goto :failed
)
if not exist "%FINAL_DIST%\_internal\engine_cpu\DeepSeekOCR_CPU.exe" (
    echo ERROR: 最终 CPU 引擎缺失。
    goto :failed
)
if not exist "%FINAL_DIST%\_internal\engine_gpu\DeepSeekOCR_GPU.exe" (
    echo ERROR: 最终 GPU 引擎缺失。
    goto :failed
)

echo 最终发行目录：
echo   %FINAL_DIST%
echo.

rem ================================================================
echo [6/6] 构建 Inno Setup 安装包...
rem ================================================================

set "ISCC="
for /f "delims=" %%I in ('where iscc.exe 2^>nul') do (
    if not defined ISCC set "ISCC=%%I"
)
if not defined ISCC if exist "%ProgramFiles%\Inno Setup 7\ISCC.exe" set "ISCC=%ProgramFiles%\Inno Setup 7\ISCC.exe"
if not defined ISCC if exist "%ProgramFiles(x86)%\Inno Setup 7\ISCC.exe" set "ISCC=%ProgramFiles(x86)%\Inno Setup 7\ISCC.exe"
if not defined ISCC if exist "%ProgramFiles%\Inno Setup 6\ISCC.exe" set "ISCC=%ProgramFiles%\Inno Setup 6\ISCC.exe"
if not defined ISCC if exist "%ProgramFiles(x86)%\Inno Setup 6\ISCC.exe" set "ISCC=%ProgramFiles(x86)%\Inno Setup 6\ISCC.exe"

if not defined ISCC (
    echo WARNING: 未找到 Inno Setup 编译器 ISCC.exe，跳过安装包构建。
    echo         最终应用目录：%FINAL_DIST%
    goto :success
)

if not exist "%ROOT%installer\DeepSeekOCR.iss" (
    echo WARNING: 缺少 installer\DeepSeekOCR.iss，跳过安装包构建。
    echo         最终应用目录：%FINAL_DIST%
    goto :success
)

"%ISCC%" "%ROOT%installer\DeepSeekOCR.iss"
if errorlevel 1 (
    echo ERROR: Inno Setup 构建失败。
    goto :failed
)

echo.
echo ================================================================
echo  构建完成
echo ================================================================
echo  最终应用目录：%FINAL_DIST%
echo  安装包：%ROOT%output\installer
echo.
goto :success

:missing
echo ERROR: 构建产物缺失。
goto :failed

:failed
echo.
echo ================================================================
echo  构建失败
echo ================================================================
echo.
pause
exit /b 1

:success
echo 构建流程结束。
pause
endlocal
exit /b 0
