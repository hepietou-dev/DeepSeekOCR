# DeepSeek OCR v2.0.1

将**扫描 PDF** 转换为**可搜索 PDF** 的 Windows 桌面工具。基于 PaddleOCR（PP-OCRv5）识别 + DeepSeek 单字符级校对 + PyMuPDF 写入隐形文字层，可实时显示处理进度与逐页统计，并按需输出 TXT / JSON。

本版本在原有"仅 CPU"版本（运行良好）基础上，新增 **NVIDIA GPU 加速**（RTX 20/30/40 系实测）与**输出 PDF 质量/体积控制**。

![界面预览](docs/ui_preview.png)

---

## 一、核心特性

| 特性 | 说明 |
|---|---|
| OCR 引擎 | PaddleOCR 3.x（PP-OCRv5 server / mobile），本地模型，离线可用 |
| DeepSeek 校对 | 保持原框架：多页批量、强制关闭 thinking、只允许"一字符换一字符"、默认只校低置信度行 |
| 计算设备 | **自动选择**：NVIDIA GPU（20/30/40 系）→ 无 GPU 时回退 CPU（集显可用） |
| GPU 兼容 | 内置 CUDA 12.9 运行时（无需单独安装 CUDA / cuDNN）；RTX 20/30/40 系实测可用，50 系取决于显卡与驱动 |
| 清理旧文字层 | 处理前清理已有 OCR / PDF 文字层（默认开启，可关闭），避免双重 OCR |
| OCR DPI | 用户可选 180/200/240/300，影响识别精度与文字层定位 |
| 竖排繁体 | 自动检测竖排（多数行框高>宽且多列），按"从右到左、列内从上到下"排序 |
| 输出质量/体积 | 四档预设：原图质量 / 高质量 / 均衡 / 高压缩（见 §四） |
| 批量处理 | 可一次选择多个 PDF，按列表顺序逐个处理；单个失败不中断队列 |
| 中止处理 | 「停止处理」立即终止当前引擎进程并结束队列，已完成/未处理状态会保留 |
| 处理进度 | 逐页进度条 + 当前文件逐页表格（用时/行数/字数/低置信度/段落）+ 批量状态表 + 运行日志 |
| 免管理员 | 缓存/临时目录自动指向用户可写位置，不写 `~/.paddlex`，无需管理员权限 |
| 界面 | 渐变标题栏、卡片式分区、强调色按钮、应用图标；整页可滚动，进度区高度可拖动调整 |
| 配置方案 | 内置「小白（省心）」「进阶（高质量）」两套预设；可把当前设置保存为「我的配置」，下次启动自动载入 |
| 附加输出 | TXT / JSON 可分别勾选；只需要成品 PDF 时可全部关闭 |
| 交付形态 | 图形界面 exe + Inno Setup 安装/卸载包 |

## 二、目录结构

```
DeepSeekOCR_v2/
├── src/                     核心引擎源码
│   ├── ocr_engine.py        主引擎（PaddleOCR + DeepSeek + PDF 写入）
│   ├── engine_proc.py       引擎子进程启动（ConPTY，实时输出）
│   └── pdf_quality.py       输出质量/体积预设档位
├── app/
│   └── ocr_gui.py           图形界面（tkinter，调度 CPU/GPU 引擎）
├── engines/                 引擎入口（内容相同，打包环境不同）
│   ├── entry_cpu.py         CPU 引擎入口
│   └── entry_gpu.py         GPU 引擎入口
├── models/                  PaddleOCR 本地模型（det + rec，已随仓库提供）
├── build/
│   ├── setup_venvs.ps1      一键创建 CPU/GPU 两个虚拟环境
│   ├── build_all.bat        一键打包 GUI + 双引擎 + 安装包
│   └── DeepSeekOCR_*.spec   PyInstaller 打包规格
├── installer/
│   └── DeepSeekOCR.iss      Inno Setup 安装/卸载脚本
├── docs/                    文档
├── sample/                  示例输入/输出
└── output/                  构建产物（dist、安装包）
```

## 三、运行环境

- **操作系统**：Windows 10/11 x64
- **CPU 模式**：无需任何显卡，集显即可
- **GPU 模式（NVIDIA）**：
  - 显卡：RTX 20/30/40 系（实测）；50 系视驱动与运行时支持
  - 驱动：**≥ 576.02**（建议安装最新 Game Ready / Studio 驱动）
  - 无需手动安装 CUDA Toolkit / cuDNN（已随程序内置）
- **DeepSeek**：可选；需 `DEEPSEEK_API_KEY` 环境变量或界面填写 API Key

## 四、输出质量档位

| 档位 | 行为 | 适用 |
|---|---|---|
| 原图质量（体积最大） | 保留原图不动，仅叠加隐形文字层 | 需要无损、后续再处理 |
| 高质量 | 图片封顶 300 DPI、JPEG 90 | 画质优先 |
| 均衡（推荐） | 图片封顶 200 DPI、JPEG 78 | 日常使用 |
| 高压缩（体积最小） | 图片封顶 150 DPI、转灰度、JPEG 55 | 存档/分享 |

> 说明：压缩档位会把处理范围内"含图片的页面"按 `min(源 DPI, 档位 DPI)` 重渲染为 JPEG（绝不放大低分辨率原图），矢量页面原样保留。隐形文字层会嵌入一个 CJK 字体子集（约 1.7MB 一次性开销），多页文档中占比可忽略。

## 五、快速开始（源码运行）

```bat
cd DeepSeekOCR_v2
powershell -ExecutionPolicy Bypass -File build\setup_venvs.ps1   :: 创建 venv-cpu / venv-gpu
venv-cpu\Scripts\python.exe app\ocr_gui.py                       :: 启动 GUI（开发模式）
```

命令行直接跑引擎：

```bat
:: CPU
venv-cpu\Scripts\python.exe engines\entry_cpu.py in.pdf out.pdf --device cpu --deepseek off --quality balanced

:: GPU（20/30/40/50 系）
venv-gpu\Scripts\python.exe engines\entry_gpu.py in.pdf out.pdf --device gpu:0 --deepseek lowconf --quality high
```

## 六、打包与安装

> 本仓库不含 `output/` 编译产物（约 7.4GB，Git 不跟踪）。如需成品，请按下方步骤自行打包，
> 产物位于 `output\dist\DeepSeekOCR\DeepSeekOCR.exe` 与 `output\installer\DeepSeekOCR_Setup_v2.0.1.exe`。

```bat
cd DeepSeekOCR_v2
build\build_all.bat
```

产物：
- 可运行目录：`output\dist\DeepSeekOCR\DeepSeekOCR.exe`
- 安装包：`output\installer\DeepSeekOCR_Setup_v2.0.1.exe`（约 2.35 GB，安装后约 5.2 GB）

> 安装过程需要管理员权限（写入 Program Files）；**程序运行本身不需要管理员权限**。
> 卸载会删除安装目录，但保留 `%LOCALAPPDATA%\DeepSeekOCR` 下的个人配置与缓存。

详细见 [`docs/构建指南.md`](docs/构建指南.md)、[`docs/兼容矩阵.md`](docs/兼容矩阵.md)、[`docs/使用手册.md`](docs/使用手册.md)。

## 七、已知说明

1. 输出 PDF 体积 = 压缩后图片 + 隐形文字层字体（一次性 ~1.7MB）。单页小文件时字体占大头，多页书籍时图片占大头。
2. GPU 引擎已内置 CUDA 12.9 运行时；更换 paddle 版本后，请先用 `docs/兼容矩阵.md` 里的方法复核架构集合。
3. DeepSeek 模型为 `deepseek-flash`（thinking 关闭）；若官方模型名变化，改 `src/ocr_engine.py` 顶部的 `DEEPSEEK_MODEL`。
