# -*- coding: utf-8 -*-
"""
DeepSeek OCR 图形界面（v2.0.2 批量版）。

职责：
  - 多选 PDF，按列表顺序逐个处理；
  - 实时显示进度条、当前文件逐页结果、批量状态与运行日志；
  - TXT / JSON 附加输出可分别开关；
  - 运行环境自适配：把 PaddleX 缓存/临时目录指向可写位置，
    不再需要管理员权限，也不写用户目录下的 .paddlex。
"""

import os
import json
import queue
import re
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from pathlib import Path

import tkinter as tk
from tkinter import ttk, filedialog, messagebox

# 允许 `python app/ocr_gui.py` 直接运行
_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from src.pdf_quality import PROFILES, DEFAULT_PROFILE_KEY  # noqa: E402
from src.engine_proc import run_engine, STOP_EXIT_CODE  # noqa: E402


PACKAGED = getattr(sys, "frozen", False)

if PACKAGED:
    INTERNAL = Path(sys._MEIPASS)
    CPU_EXE = INTERNAL / "engine_cpu" / "DeepSeekOCR_CPU.exe"
    GPU_EXE = INTERNAL / "engine_gpu" / "DeepSeekOCR_GPU.exe"
    MODELS_DIR = INTERNAL / "models"
else:
    BASE_DIR = _ROOT
    CPU_SCRIPT = BASE_DIR / "engines" / "entry_cpu.py"
    GPU_SCRIPT = BASE_DIR / "engines" / "entry_gpu.py"
    VENV_CPU = BASE_DIR / "venv-cpu" / "Scripts" / "python.exe"
    VENV_GPU = BASE_DIR / "venv-gpu" / "Scripts" / "python.exe"
    MODELS_DIR = BASE_DIR / "models"


if PACKAGED:
    ASSET_DIR = INTERNAL / "assets"
else:
    ASSET_DIR = _ROOT / "app" / "assets"

APP_ICON = ASSET_DIR / "app.ico"
LOGO_128 = ASSET_DIR / "logo_128.png"
LOGO_HEADER = ASSET_DIR / "logo_64.png"


QUALITY_LABELS = [p.label for p in PROFILES.values()]
QUALITY_LABEL_TO_KEY = {p.label: p.key for p in PROFILES.values()}
DEFAULT_QUALITY_LABEL = PROFILES[DEFAULT_PROFILE_KEY].label

# 两套可选默认配置（个人配置保存在 settings.json）
PRESETS = {
    "小白（省心）": {
        "dpi": "240", "ocr": "server", "device": "auto",
        "quality": "original", "deepseek": "off",
        "txt": True, "json": False, "remove_ocr": True,
    },
    "进阶（高质量）": {
        "dpi": "300", "ocr": "server", "device": "auto",
        "quality": "original", "deepseek": "lowconf",
        "txt": True, "json": True, "remove_ocr": True,
    },
}


def config_file_path() -> Path:
    base = os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA")
    if base:
        return Path(base) / "DeepSeekOCR" / "settings.json"
    return Path.home() / ".deepseekocr" / "settings.json"


def format_duration(seconds: float) -> str:
    """把秒数格式化为 12s / 3m05s / 1h02m 形式。"""
    seconds = max(0, int(round(seconds)))
    minutes, sec = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f"{hours}h{minutes:02d}m"
    if minutes:
        return f"{minutes}m{sec:02d}s"
    return f"{sec}s"


class OCRGUI:
    def __init__(self, root):
        self.root = root
        self.root.title("DeepSeek OCR - Searchable PDF (v2.0.2)")
        self.root.minsize(1000, 760)

        self.log_queue = queue.Queue()
        self.running = False
        self.stop_event = threading.Event()
        self.was_stopped = False
        self._close_after_stop = False
        self._pending_log = []
        self._gpu_probe_cache = None
        self._nvidia_present = None

        # 待处理列表与批量状态
        self.files: list[Path] = []
        self.batch: list[dict] = []
        self.current_index = None

        # 当前文件的进度 / 统计
        self.total_pages = 0
        self.expected_pages = 0
        self.done_pages = 0
        self.current_page = None
        self.pending_page = {}
        self.sum_lines = 0
        self.sum_chars = 0
        self.sum_lowconf = 0
        self.page_times = []
        self.file_started_at = time.perf_counter()
        self.batch_started_at = time.perf_counter()

        self.emit_txt = True
        self.emit_json = True

        # 布局状态（输入/输出控件引用，运行中禁用）
        self.add_button = None
        self.remove_button = None
        self.clear_button = None
        self.stop_button = None
        self.status_label = None

        self.configure_styles()

        try:
            self.root.iconbitmap(default=str(APP_ICON))
        except Exception:
            pass
        try:
            self._icon_photo = tk.PhotoImage(file=str(LOGO_128))
            self.root.iconphoto(True, self._icon_photo)
        except Exception:
            self._icon_photo = None
        try:
            self._logo_header = tk.PhotoImage(file=str(LOGO_HEADER))
        except Exception:
            self._logo_header = None

        self.build_ui()
        self.load_config()
        self.apply_geometry()
        self.root.protocol("WM_DELETE_WINDOW", self.on_close)
        self.poll_log_queue()

    # ------------------------------------------------------------------
    # 界面
    # ------------------------------------------------------------------
    # ------------------------------------------------------------------
    # 视觉主题
    # ------------------------------------------------------------------
    def configure_styles(self):
        self.colors = {
            "bg": "#f2f5fb",
            "card": "#ffffff",
            "text": "#1f2937",
            "muted": "#64748b",
            "accent": "#2563eb",
            "accent_dark": "#1d4ed8",
            "danger": "#dc2626",
            "border": "#dbe4f0",
        }

        self.root.configure(bg=self.colors["bg"])

        style = ttk.Style(self.root)
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass

        bg = self.colors["bg"]
        card = self.colors["card"]
        text = self.colors["text"]
        muted = self.colors["muted"]
        accent = self.colors["accent"]
        danger = self.colors["danger"]
        border = self.colors["border"]

        style.configure(".", font=("Microsoft YaHei UI", 10),
                        background=card, foreground=text)

        style.configure("Root.TFrame", background=bg)
        style.configure("TFrame", background=card)
        style.configure("TLabel", background=card, foreground=text)
        style.configure("Root.TLabel", background=bg, foreground=text)
        style.configure("Muted.TLabel", background=card, foreground=muted)
        style.configure("MutedRoot.TLabel", background=bg, foreground=muted)
        style.configure("Pct.TLabel", background=card, foreground=accent,
                        font=("Microsoft YaHei UI", 10, "bold"))
        style.configure("Status.TLabel", background=bg, foreground=accent,
                        font=("Microsoft YaHei UI", 10, "bold"))
        style.configure("Badge.TLabel", background="#e0e7ff",
                        foreground="#1e40af", padding=(8, 2),
                        font=("Microsoft YaHei UI", 9, "bold"))

        style.configure(
            "TLabelframe", background=card, bordercolor=border,
            lightcolor=border, darkcolor=border, relief="solid", borderwidth=1,
        )
        style.configure(
            "TLabelframe.Label", background=card, foreground=accent,
            font=("Microsoft YaHei UI", 10, "bold"),
        )

        style.configure(
            "TButton", background="#e8eef9", foreground="#1e3a8a",
            padding=(12, 6), borderwidth=0, relief="flat", focusthickness=0,
        )
        style.map(
            "TButton",
            background=[("active", "#dbe7fb"), ("disabled", "#eef1f6")],
            foreground=[("disabled", "#9aa4b2")],
        )

        style.configure(
            "Accent.TButton", background=accent, foreground="white",
            padding=(20, 9), borderwidth=0, relief="flat",
            font=("Microsoft YaHei UI", 10, "bold"), focusthickness=0,
        )
        style.map(
            "Accent.TButton",
            background=[("active", "#1d4ed8"), ("disabled", "#9db8ea")],
            foreground=[("disabled", "#f1f5ff")],
        )

        style.configure(
            "Danger.TButton", background=danger, foreground="white",
            padding=(16, 9), borderwidth=0, relief="flat",
            font=("Microsoft YaHei UI", 10, "bold"), focusthickness=0,
        )
        style.map(
            "Danger.TButton",
            background=[("active", "#b91c1c"), ("disabled", "#e5a3a3")],
            foreground=[("disabled", "#fff1f1")],
        )

        style.configure("TCheckbutton", background=card, foreground=text)
        style.configure("Root.TCheckbutton", background=bg, foreground=text)

        style.configure("TEntry", fieldbackground="white", bordercolor=border,
                        lightcolor=border, darkcolor=border, padding=4)
        style.configure("TCombobox", fieldbackground="white", background="white",
                        arrowcolor=accent, padding=3)
        style.map("TCombobox", fieldbackground=[("readonly", "white")])

        style.configure(
            "Accent.Horizontal.TProgressbar", troughcolor="#e6ecf7",
            background=accent, lightcolor=accent, darkcolor=accent,
            bordercolor="#e6ecf7", thickness=14,
        )

        style.configure(
            "Treeview", background="white", fieldbackground="white",
            foreground=text, rowheight=26, borderwidth=0,
            font=("Microsoft YaHei UI", 9),
        )
        style.configure(
            "Treeview.Heading", background="#eaf0fb", foreground="#1e3a8a",
            font=("Microsoft YaHei UI", 9, "bold"), relief="flat",
            padding=(6, 6),
        )
        style.map(
            "Treeview",
            background=[("selected", "#dbeafe")],
            foreground=[("selected", "#1e3a8a")],
        )

        style.configure("TNotebook", background=card, borderwidth=0)
        style.configure(
            "TNotebook.Tab", background="#eef2f9", foreground="#475569",
            padding=(16, 7), font=("Microsoft YaHei UI", 9, "bold"),
        )
        style.map(
            "TNotebook.Tab",
            background=[("selected", card)],
            foreground=[("selected", accent)],
            expand=[("selected", (0, 0, 0, 1))],
        )

        style.configure(
            "Vertical.TScrollbar", background="#c7d2fe", troughcolor=bg,
            bordercolor=bg, arrowcolor=accent, gripcount=0, width=14,
        )

    def _draw_header(self, event=None):
        canvas = self.header_canvas
        width = event.width if event else canvas.winfo_width()
        if width <= 1:
            width = max(900, self.root.winfo_width())
        if getattr(self, "_header_width", -1) == width and canvas.find_withtag("hdrbg"):
            return

        self._header_width = width
        height = 88
        canvas.delete("all")

        # 用 48 个色块模拟渐变。逐像素画线在低配电脑上会明显卡顿。
        colors = getattr(self, "_header_colors", None)
        if colors is None:
            c1 = (30, 58, 138)
            c2 = (109, 40, 217)
            colors = []
            for i in range(48):
                t = i / 47
                colors.append("#%02x%02x%02x" % tuple(
                    int(a + (b - a) * t) for a, b in zip(c1, c2)
                ))
            self._header_colors = colors

        bands = len(colors)
        band_w = width / bands
        for i, color in enumerate(colors):
            x0 = int(i * band_w)
            x1 = width if i == bands - 1 else int((i + 1) * band_w)
            canvas.create_rectangle(
                x0, 0, x1, height, fill=color, outline=color, tags="hdrbg"
            )

        if self._logo_header is not None:
            canvas.create_image(18, 12, image=self._logo_header, anchor="nw")

        canvas.create_text(
            96, 25, text="DeepSeek OCR", anchor="w", fill="white",
            font=("Microsoft YaHei UI", 20, "bold"),
        )
        canvas.create_text(
            96, 58, text="扫描 PDF → 可搜索 PDF · 批量处理 · 实时逐页进度",
            anchor="w", fill="#dbeafe", font=("Microsoft YaHei UI", 10),
        )
        canvas.create_text(
            width - 20, 22, text="v2.0.2", anchor="e", fill="#c7d2fe",
            font=("Microsoft YaHei UI", 9, "bold"),
        )

    def apply_geometry(self):
        screen_w = self.root.winfo_screenwidth()
        screen_h = self.root.winfo_screenheight()
        try:
            scale = max(1.0, self.root.winfo_fpixels("1i") / 96.0)
        except Exception:
            scale = 1.0

        width = min(
            max(int(1180 * scale), int(screen_w * 0.68)),
            int(1900 * scale),
            screen_w - 40,
        )
        height = min(
            max(int(840 * scale), int(screen_h * 0.94)),
            int(1250 * scale),
            screen_h - 70,
        )
        x = max(0, (screen_w - width) // 2)
        y = max(0, (screen_h - height) // 2 - 20)
        self.root.geometry(f"{width}x{height}+{x}+{y}")
        self.root.minsize(min(width, int(1000 * scale)), min(height, int(760 * scale)))

    def build_ui(self):
        self.header_canvas = tk.Canvas(
            self.root, height=88, highlightthickness=0, bd=0, bg="#1e3a8a"
        )
        self.header_canvas.pack(fill="x")
        self.header_canvas.bind("<Configure>", self._draw_header)

        shell = ttk.Frame(self.root, style="Root.TFrame")
        shell.pack(fill="both", expand=True)

        self.canvas = tk.Canvas(
            shell, bg=self.colors["bg"], highlightthickness=0, bd=0,
            yscrollincrement=24,
        )
        page_scroll = ttk.Scrollbar(
            shell, orient="vertical", command=self.canvas.yview,
            style="Vertical.TScrollbar",
        )
        self.canvas.configure(yscrollcommand=page_scroll.set)
        self.canvas.pack(side="left", fill="both", expand=True)
        page_scroll.pack(side="right", fill="y")

        main = ttk.Frame(
            self.canvas, style="Root.TFrame", padding=(14, 12, 14, 14)
        )
        self._content = main
        self._canvas_window = self.canvas.create_window(
            (0, 0), window=main, anchor="nw"
        )
        main.bind("<Configure>", self._on_content_configure)
        self.canvas.bind("<Configure>", self._on_canvas_configure)
        self.root.bind_all("<MouseWheel>", self._on_mousewheel, add="+")

        # 配置方案
        preset_frame = ttk.LabelFrame(
            main, text="配置方案（可保存为我的配置）", padding=10
        )
        preset_frame.pack(fill="x", pady=(0, 7))

        preset_row = ttk.Frame(preset_frame)
        preset_row.pack(fill="x")

        ttk.Label(preset_row, text="预设：").pack(side="left")

        self.preset_var = tk.StringVar(value="小白（省心）")
        self.preset_combo = ttk.Combobox(
            preset_row,
            textvariable=self.preset_var,
            values=["小白（省心）", "进阶（高质量）", "我的配置"],
            width=16,
            state="readonly",
        )
        self.preset_combo.pack(side="left")
        self.preset_combo.bind("<<ComboboxSelected>>", self._on_preset_selected)

        self.save_cfg_button = ttk.Button(
            preset_row, text="保存为我的配置", command=self.save_config
        )
        self.save_cfg_button.pack(side="left", padx=(12, 0))

        self.reset_cfg_button = ttk.Button(
            preset_row, text="恢复推荐（小白）", command=self.reset_preset
        )
        self.reset_cfg_button.pack(side="left", padx=(8, 0))

        ttk.Label(
            preset_frame,
            text="小白：240 DPI · 原图质量 · 只加 TXT；进阶：300 DPI · 原图质量 · TXT+JSON+DeepSeek 校对",
            style="Muted.TLabel",
        ).pack(anchor="w", pady=(5, 0))

        # 1. 输入
        input_frame = ttk.LabelFrame(
            main, text="1. 输入 PDF（可多选，按列表顺序逐个处理）", padding=10
        )
        input_frame.pack(fill="x", pady=(0, 7))

        list_row = ttk.Frame(input_frame)
        list_row.pack(fill="x")

        self.file_list = tk.Listbox(
            list_row,
            height=3,
            selectmode="extended",
            activestyle="none",
            exportselection=False,
            font=("Microsoft YaHei UI", 9),
            bg="white",
            fg=self.colors["text"],
            selectbackground=self.colors["accent"],
            selectforeground="white",
            relief="flat",
            highlightthickness=1,
            highlightbackground=self.colors["border"],
            highlightcolor=self.colors["accent"],
            bd=0,
        )
        self.file_list.pack(side="left", fill="both", expand=True)

        list_scroll = ttk.Scrollbar(
            list_row, orient="vertical", command=self.file_list.yview
        )
        list_scroll.pack(side="left", fill="y")
        self.file_list.configure(yscrollcommand=list_scroll.set)

        btn_col = ttk.Frame(list_row)
        btn_col.pack(side="left", fill="y", padx=(8, 0))

        self.add_button = ttk.Button(
            btn_col, text="添加 PDF…", command=self.add_files, width=12
        )
        self.add_button.pack(fill="x")
        self.remove_button = ttk.Button(
            btn_col, text="移除选中", command=self.remove_selected, width=12
        )
        self.remove_button.pack(fill="x", pady=(4, 0))
        self.clear_button = ttk.Button(
            btn_col, text="清空列表", command=self.clear_files, width=12
        )
        self.clear_button.pack(fill="x", pady=(4, 0))

        self.file_count_var = tk.StringVar(value="尚未添加文件")
        ttk.Label(
            input_frame, textvariable=self.file_count_var, style="Badge.TLabel"
        ).pack(anchor="w", pady=(6, 0))

        # 2. 输出
        output_frame = ttk.LabelFrame(main, text="2. 输出", padding=10)
        output_frame.pack(fill="x", pady=(0, 7))

        out_top = ttk.Frame(output_frame)
        out_top.pack(fill="x")

        self.out_dir_var = tk.StringVar()
        ttk.Entry(out_top, textvariable=self.out_dir_var).pack(
            side="left", fill="x", expand=True
        )
        ttk.Button(
            out_top, text="选择文件夹…", command=self.choose_output_dir
        ).pack(side="left", padx=(10, 0))

        out_bottom = ttk.Frame(output_frame)
        out_bottom.pack(fill="x", pady=(8, 0))

        ttk.Label(out_bottom, text="附加输出：").pack(side="left")

        self.txt_var = tk.BooleanVar(value=True)
        self.json_var = tk.BooleanVar(value=True)

        ttk.Checkbutton(
            out_bottom, text="TXT 纯文本", variable=self.txt_var
        ).pack(side="left", padx=(4, 0))
        ttk.Checkbutton(
            out_bottom, text="JSON（逐行坐标/置信度）", variable=self.json_var
        ).pack(side="left", padx=(16, 0))

        ttk.Label(
            out_bottom,
            text="输出文件命名为「原名_OCR.pdf」；只要成品 PDF 可全部取消勾选",
            style="Muted.TLabel",
        ).pack(side="left", padx=(16, 0))

        # 3. OCR 设置
        settings = ttk.LabelFrame(main, text="3. OCR 设置", padding=10)
        settings.pack(fill="x", pady=(0, 7))

        ttk.Label(settings, text="DPI：").grid(
            row=0, column=0, sticky="w", padx=(0, 6), pady=3
        )
        self.dpi_var = tk.StringVar(value="240")
        ttk.Combobox(
            settings,
            textvariable=self.dpi_var,
            values=["180", "200", "240", "300"],
            width=8,
            state="readonly",
        ).grid(row=0, column=1, sticky="w", pady=3)

        ttk.Label(settings, text="OCR 模型：").grid(
            row=0, column=2, sticky="w", padx=(30, 6), pady=3
        )
        self.ocr_var = tk.StringVar(value="server")
        ttk.Combobox(
            settings,
            textvariable=self.ocr_var,
            values=["server", "mobile"],
            width=10,
            state="readonly",
        ).grid(row=0, column=3, sticky="w", pady=3)
        ttk.Label(settings, text="server 精度较高，mobile 速度较快").grid(
            row=0, column=4, sticky="w", padx=(10, 0)
        )

        ttk.Label(settings, text="计算设备：").grid(
            row=1, column=0, sticky="w", padx=(0, 6), pady=3
        )
        self.device_var = tk.StringVar(value="auto")
        ttk.Combobox(
            settings,
            textvariable=self.device_var,
            values=["auto", "cpu", "gpu"],
            width=12,
            state="readonly",
        ).grid(row=1, column=1, sticky="w", pady=3)
        ttk.Label(
            settings,
            text="auto = 自动选择（优先 GPU）；gpu = NVIDIA GPU；cpu = CPU",
        ).grid(row=1, column=2, columnspan=3, sticky="w", padx=(8, 0))

        ttk.Label(settings, text="处理页码：").grid(
            row=2, column=0, sticky="w", pady=3
        )
        self.start_var = tk.StringVar(value="1")
        self.end_var = tk.StringVar()
        ttk.Label(settings, text="从").grid(row=2, column=1, sticky="e")
        ttk.Entry(settings, textvariable=self.start_var, width=7).grid(
            row=2, column=2, sticky="w"
        )
        ttk.Label(settings, text="到").grid(row=2, column=3, sticky="e")
        ttk.Entry(settings, textvariable=self.end_var, width=7).grid(
            row=2, column=4, sticky="w"
        )
        ttk.Label(settings, text="结束页留空 = 处理到最后一页").grid(
            row=2, column=5, sticky="w", padx=(10, 0)
        )

        quality_row = ttk.Frame(settings)
        quality_row.grid(row=3, column=0, columnspan=6, sticky="ew", pady=(2, 0))
        ttk.Label(quality_row, text="输出质量：").pack(side="left")
        self.quality_var = tk.StringVar(value=DEFAULT_QUALITY_LABEL)
        ttk.Combobox(
            quality_row,
            textvariable=self.quality_var,
            values=QUALITY_LABELS,
            width=24,
            state="readonly",
        ).pack(side="left")
        self.quality_hint = ttk.Label(
            quality_row,
            text=PROFILES[DEFAULT_PROFILE_KEY].description,
            style="Muted.TLabel",
        )
        self.quality_hint.pack(side="left", padx=(10, 0))
        self.quality_var.trace_add("write", self.on_quality_change)

        # 4. DeepSeek
        deepseek_frame = ttk.LabelFrame(main, text="4. DeepSeek 校对", padding=10)
        deepseek_frame.pack(fill="x", pady=(0, 7))

        ttk.Label(deepseek_frame, text="模式：").grid(row=0, column=0, sticky="w")
        self.deepseek_var = tk.StringVar(value="lowconf")
        ttk.Combobox(
            deepseek_frame,
            textvariable=self.deepseek_var,
            values=["off", "lowconf", "all"],
            width=14,
            state="readonly",
        ).grid(row=0, column=1, sticky="w")
        ttk.Label(
            deepseek_frame,
            text="off = 不使用；lowconf = 仅校对低置信度行；all = 全部校对",
        ).grid(row=0, column=2, sticky="w", padx=(10, 0))

        ttk.Label(deepseek_frame, text="API Key（留空用环境变量）：").grid(
            row=1, column=0, sticky="w", pady=(7, 0)
        )
        self.api_key_var = tk.StringVar()
        ttk.Entry(
            deepseek_frame, textvariable=self.api_key_var, show="*"
        ).grid(row=1, column=1, columnspan=2, sticky="ew", pady=(7, 0))
        deepseek_frame.columnconfigure(2, weight=1)

        # 操作按钮
        button_frame = ttk.Frame(main, style="Root.TFrame")
        button_frame.pack(fill="x", pady=(0, 8))

        self.start_button = ttk.Button(
            button_frame, text="▶  开始处理", style="Accent.TButton",
            command=self.start_batch,
        )
        self.start_button.pack(side="left")

        self.stop_button = ttk.Button(
            button_frame, text="■  停止处理", style="Danger.TButton",
            command=self.stop_batch, state="disabled",
        )
        self.stop_button.pack(side="left", padx=(8, 0))

        self.open_button = ttk.Button(
            button_frame,
            text="打开输出文件夹",
            command=self.open_output_folder,
            state="disabled",
        )
        self.open_button.pack(side="left", padx=(12, 0))

        self.remove_ocr_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(
            button_frame,
            text="处理前清除已有文字层",
            variable=self.remove_ocr_var,
            style="Root.TCheckbutton",
        ).pack(side="left", padx=(16, 0))

        self.status_var = tk.StringVar(value="等待开始")
        self.status_label = ttk.Label(
            button_frame, textvariable=self.status_var, style="Status.TLabel"
        )
        self.status_label.pack(side="right")

        # 可拖动分隔条：用于调整下方“处理进度”区域高度
        self.sash = tk.Frame(
            main, height=18, bg=self.colors["bg"], cursor="sb_v_double_arrow"
        )
        self.sash.pack(fill="x", pady=(2, 2))

        self.sash_grip = tk.Label(
            self.sash,
            text="⇕  拖动调整进度区高度",
            bg=self.colors["bg"],
            fg="#94a3b8",
            font=("Microsoft YaHei UI", 8),
            cursor="sb_v_double_arrow",
        )
        self.sash_grip.pack()

        for widget in (self.sash, self.sash_grip):
            widget.bind("<ButtonPress-1>", self._sash_press)
            widget.bind("<B1-Motion>", self._sash_drag)

        # 处理进度（高度可通过上方分隔条调整）
        self.progress_frame = ttk.LabelFrame(main, text="处理进度", padding=10)
        self.progress_frame.pack(fill="x")
        self.progress_frame.pack_propagate(False)
        initial_progress_height = max(
            420, min(780, int(self.root.winfo_screenheight() * 0.45))
        )
        self.progress_frame.configure(height=initial_progress_height)
        progress_frame = self.progress_frame

        info_row = ttk.Frame(progress_frame)
        info_row.pack(fill="x")

        self.progress_info_var = tk.StringVar(value="尚未开始")
        ttk.Label(info_row, textvariable=self.progress_info_var).pack(side="left")

        self.percent_var = tk.StringVar(value="")
        ttk.Label(
            info_row,
            textvariable=self.percent_var,
            style="Pct.TLabel",
        ).pack(side="right")

        self.progress = ttk.Progressbar(
            progress_frame, mode="determinate", maximum=100, value=0,
            style="Accent.Horizontal.TProgressbar",
        )
        self.progress.pack(fill="x", pady=(7, 5))

        self.summary_var = tk.StringVar(value="")
        ttk.Label(
            progress_frame, textvariable=self.summary_var, style="Muted.TLabel"
        ).pack(anchor="w", pady=(0, 6))

        self.notebook = ttk.Notebook(progress_frame)
        self.notebook.pack(fill="both", expand=True)

        # 逐页结果
        self.page_tab = ttk.Frame(self.notebook, padding=2)
        self.notebook.add(self.page_tab, text="逐页结果")

        page_columns = ("page", "time", "lines", "chars", "lowconf", "paras")
        self.page_tree = ttk.Treeview(
            self.page_tab, columns=page_columns, show="headings",
            height=6, selectmode="browse",
        )
        page_headings = {
            "page": ("页码", 70), "time": ("用时(s)", 80),
            "lines": ("行数", 70), "chars": ("字数", 80),
            "lowconf": ("低置信度行", 100), "paras": ("段落", 60),
        }
        for key, (text, width) in page_headings.items():
            self.page_tree.heading(key, text=text)
            self.page_tree.column(key, width=width, anchor="center", stretch=True)
        self.page_tree.tag_configure("odd", background="#ffffff")
        self.page_tree.tag_configure("even", background="#f8fafc")
        self.page_tree.tag_configure("warn", foreground="#b91c1c")

        page_scroll = ttk.Scrollbar(
            self.page_tab, orient="vertical", command=self.page_tree.yview
        )
        self.page_tree.configure(yscrollcommand=page_scroll.set)
        self.page_tree.pack(side="left", fill="both", expand=True)
        page_scroll.pack(side="right", fill="y")

        # 批量进度
        self.batch_tab = ttk.Frame(self.notebook, padding=2)
        self.notebook.add(self.batch_tab, text="批量进度")

        batch_columns = ("idx", "name", "pages", "lines", "chars",
                         "lowconf", "time", "status")
        self.batch_tree = ttk.Treeview(
            self.batch_tab, columns=batch_columns, show="headings",
            height=6, selectmode="browse",
        )
        batch_headings = {
            "idx": ("#", 40), "name": ("文件", 260), "pages": ("页数", 80),
            "lines": ("行数", 60), "chars": ("字数", 70),
            "lowconf": ("低置信度", 85), "time": ("用时", 70),
            "status": ("状态", 90),
        }
        for key, (text, width) in batch_headings.items():
            self.batch_tree.heading(key, text=text)
            anchor = "w" if key == "name" else "center"
            self.batch_tree.column(key, width=width, anchor=anchor, stretch=True)
        self.batch_tree.tag_configure("odd", background="#ffffff")
        self.batch_tree.tag_configure("even", background="#f8fafc")
        self.batch_tree.tag_configure("ok", foreground="#15803d")
        self.batch_tree.tag_configure("fail", foreground="#b91c1c")
        self.batch_tree.tag_configure("warn", foreground="#b45309")
        self.batch_tree.tag_configure("muted", foreground="#94a3b8")

        batch_scroll = ttk.Scrollbar(
            self.batch_tab, orient="vertical", command=self.batch_tree.yview
        )
        self.batch_tree.configure(yscrollcommand=batch_scroll.set)
        self.batch_tree.pack(side="left", fill="both", expand=True)
        batch_scroll.pack(side="right", fill="y")

        # 运行日志
        self.log_tab = ttk.Frame(self.notebook, padding=2)
        self.notebook.add(self.log_tab, text="运行日志")

        self.log_text = tk.Text(
            self.log_tab, wrap="word", font=("Consolas", 9), height=10,
            bg="#0f172a", fg="#dbeafe", insertbackground="#dbeafe",
            relief="flat", highlightthickness=0, padx=8, pady=6,
        )
        self.log_text.pack(side="left", fill="both", expand=True)
        log_scroll = ttk.Scrollbar(
            self.log_tab, orient="vertical", command=self.log_text.yview
        )
        self.log_text.configure(yscrollcommand=log_scroll.set)
        log_scroll.pack(side="right", fill="y")

    # ------------------------------------------------------------------
    # 滚动 / 分隔条 / 配置
    # ------------------------------------------------------------------
    def _on_content_configure(self, event=None):
        try:
            self.canvas.configure(scrollregion=self.canvas.bbox("all"))
        except tk.TclError:
            pass

    def _on_canvas_configure(self, event):
        self.canvas.itemconfigure(self._canvas_window, width=event.width)

    def _refresh_scrollregion(self):
        self.canvas.update_idletasks()
        self._on_content_configure()

    def _scroll_to_progress(self):
        try:
            self.canvas.update_idletasks()
            total = max(1, self._content.winfo_height())
            offset = max(0, self.progress_frame.winfo_y() - 8)
            self.canvas.yview_moveto(min(1.0, offset / total))
        except Exception:
            pass

    def _on_mousewheel(self, event):
        widget = self.root.winfo_containing(event.x_root, event.y_root)
        if isinstance(widget, (tk.Text, tk.Listbox, ttk.Treeview, ttk.Combobox)):
            return
        step = -1 if event.delta > 0 else 1
        self.canvas.yview_scroll(step * 3, "units")

    def _sash_press(self, event):
        self._sash_start_y = event.y_root
        self._sash_start_h = self.progress_frame.winfo_height()

    def _sash_drag(self, event):
        if not hasattr(self, "_sash_start_y"):
            return
        delta = event.y_root - self._sash_start_y
        new_height = max(260, min(1000, self._sash_start_h - delta))
        self.progress_frame.configure(height=new_height)
        self._refresh_scrollregion()

    def _current_config(self) -> dict:
        return {
            "preset": self.preset_var.get(),
            "dpi": self.dpi_var.get(),
            "ocr": self.ocr_var.get(),
            "device": self.device_var.get(),
            "quality": QUALITY_LABEL_TO_KEY.get(
                self.quality_var.get(), DEFAULT_PROFILE_KEY
            ),
            "deepseek": self.deepseek_var.get(),
            "txt": bool(self.txt_var.get()),
            "json": bool(self.json_var.get()),
            "remove_ocr": bool(self.remove_ocr_var.get()),
        }

    def apply_config(self, cfg: dict):
        try:
            if cfg.get("dpi") in ("180", "200", "240", "300"):
                self.dpi_var.set(str(cfg["dpi"]))
            if cfg.get("ocr") in ("server", "mobile"):
                self.ocr_var.set(cfg["ocr"])
            if cfg.get("device") in ("auto", "cpu", "gpu"):
                self.device_var.set(cfg["device"])
            if cfg.get("deepseek") in ("off", "lowconf", "all"):
                self.deepseek_var.set(cfg["deepseek"])
            profile = PROFILES.get(cfg.get("quality", ""))
            if profile is not None:
                self.quality_var.set(profile.label)
            if "txt" in cfg:
                self.txt_var.set(bool(cfg["txt"]))
            if "json" in cfg:
                self.json_var.set(bool(cfg["json"]))
            if "remove_ocr" in cfg:
                self.remove_ocr_var.set(bool(cfg["remove_ocr"]))
        except Exception:
            pass

    def _read_saved_config(self):
        path = config_file_path()
        if not path.is_file():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return None
        return data if isinstance(data, dict) else None

    def load_config(self):
        cfg = self._read_saved_config()
        if cfg:
            self.apply_config(cfg)
            self.preset_var.set("我的配置")
        else:
            self.apply_config(PRESETS["小白（省心）"])
            self.preset_var.set("小白（省心）")

    def _on_preset_selected(self, event=None):
        name = self.preset_var.get()
        if name in PRESETS:
            self.apply_config(PRESETS[name])
            self.status_var.set(f"已应用预设：{name}")
            return

        cfg = self._read_saved_config()
        if cfg:
            self.apply_config(cfg)
            self.status_var.set("已载入我的配置")
        else:
            messagebox.showinfo(
                "尚无我的配置",
                "还没有保存过自定义配置。\n\n"
                "请先调整 DPI / 输出质量 / 附加输出等选项，"
                "然后点「保存为我的配置」。",
            )
            self.preset_var.set("小白（省心）")
            self.apply_config(PRESETS["小白（省心）"])

    def save_config(self):
        cfg = self._current_config()
        cfg["preset"] = "我的配置"
        path = config_file_path()
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(
                json.dumps(cfg, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            self.preset_var.set("我的配置")
            self.status_var.set(f"配置已保存：{path.name}")
            messagebox.showinfo(
                "配置已保存",
                "当前设置已保存为「我的配置」，下次启动会自动载入。\n\n"
                f"{path}",
            )
        except Exception as exc:  # noqa: BLE001
            messagebox.showwarning(
                "配置保存失败",
                f"无法写入配置文件：\n{path}\n\n{exc}",
            )

    def reset_preset(self):
        self.preset_var.set("小白（省心）")
        self.apply_config(PRESETS["小白（省心）"])
        self.status_var.set("已恢复推荐配置（小白）")

    def on_quality_change(self, *_):
        label = self.quality_var.get()
        profile = PROFILES.get(QUALITY_LABEL_TO_KEY.get(label, DEFAULT_PROFILE_KEY))
        if profile is not None:
            text = profile.description
            if profile.key != "original":
                text += "  ⚠ 个别扫描件上压缩档位写入较慢；若长时间停在“正在写入”，请改用原图质量。"
            self.quality_hint.config(text=text)

    # ------------------------------------------------------------------
    # 文件列表 / 输出目录
    # ------------------------------------------------------------------
    def add_files(self):
        paths = filedialog.askopenfilenames(
            title="选择 PDF（可多选）",
            filetypes=[("PDF 文件", "*.pdf"), ("所有文件", "*.*")],
        )
        if not paths:
            return

        existing = {str(p.resolve()).lower() for p in self.files}
        added = 0
        for raw in paths:
            path = Path(raw)
            if not path.is_file() or path.suffix.lower() != ".pdf":
                continue
            key = str(path.resolve()).lower()
            if key in existing:
                continue
            self.files.append(path)
            existing.add(key)
            added += 1

        self.refresh_file_list()
        if not self.out_dir_var.get().strip() and self.files:
            self.out_dir_var.set(str(self.files[0].parent))
        if added:
            self.status_var.set(f"已添加 {added} 个文件，共 {len(self.files)} 个")

    def remove_selected(self):
        if self.running:
            return
        selection = list(self.file_list.curselection())
        for index in reversed(selection):
            if 0 <= index < len(self.files):
                del self.files[index]
        self.refresh_file_list()

    def clear_files(self):
        if self.running:
            return
        self.files.clear()
        self.refresh_file_list()
        self.status_var.set("已清空文件列表")

    def refresh_file_list(self):
        self.file_list.delete(0, "end")
        for path in self.files:
            self.file_list.insert("end", path.name)
        if self.files:
            self.file_count_var.set(
                f"共 {len(self.files)} 个文件（按列表顺序逐个处理）"
            )
        else:
            self.file_count_var.set("尚未添加文件")

    def choose_output_dir(self):
        initial = self.out_dir_var.get().strip()
        if not initial and self.files:
            initial = str(self.files[0].parent)
        path = filedialog.askdirectory(title="选择输出文件夹", initialdir=initial or None)
        if path:
            self.out_dir_var.set(path)

    def open_output_folder(self):
        folder = self.out_dir_var.get().strip()
        if folder and os.path.isdir(folder):
            os.startfile(folder)

    # ------------------------------------------------------------------
    # 引擎定位 / GPU 探测
    # ------------------------------------------------------------------
    def get_engine_command(self, mode):
        if mode == "cpu":
            if PACKAGED:
                if not CPU_EXE.exists():
                    raise RuntimeError(f"找不到 CPU OCR Engine：\n{CPU_EXE}")
                return [str(CPU_EXE)], "cpu"
            py = sys.executable
            if VENV_CPU.exists():
                py = str(VENV_CPU)
            if not CPU_SCRIPT.exists():
                raise RuntimeError(f"找不到 CPU Engine：\n{CPU_SCRIPT}")
            return [py, str(CPU_SCRIPT)], "cpu"

        if mode == "gpu":
            if PACKAGED:
                if not GPU_EXE.exists():
                    raise RuntimeError(f"找不到 NVIDIA GPU Engine：\n{GPU_EXE}")
                return [str(GPU_EXE)], "gpu:0"
            if not VENV_GPU.exists():
                raise RuntimeError(f"找不到 GPU Python 环境：\n{VENV_GPU}")
            if not GPU_SCRIPT.exists():
                raise RuntimeError(f"找不到 GPU Engine：\n{GPU_SCRIPT}")
            return [str(VENV_GPU), str(GPU_SCRIPT)], "gpu:0"

        raise ValueError(f"未知计算模式：{mode}")

    def _detect_nvidia(self):
        if self._gpu_probe_cache is not None:
            return self._gpu_probe_cache
        if self._nvidia_present is not None:
            return self._nvidia_present
        try:
            result = subprocess.run(
                ["nvidia-smi", "-L"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=3,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            self._nvidia_present = result.returncode == 0
        except Exception:
            self._nvidia_present = False
        return self._nvidia_present

    def probe_gpu_engine(self, mode, stop_event=None):
        """在后台线程中探测 GPU 引擎，避免阻塞 Tk 主线程。"""
        if self._gpu_probe_cache is not None:
            return self._gpu_probe_cache
        if not self._detect_nvidia():
            self._gpu_probe_cache = False
            return False
        try:
            command, _ = self.get_engine_command(mode)
            process = subprocess.Popen(
                command + ["--device", "gpu:0", "--check-device"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            deadline = time.time() + 90
            while process.poll() is None:
                if stop_event is not None and stop_event.is_set():
                    process.terminate()
                    return False
                if time.time() > deadline:
                    process.kill()
                    return False
                time.sleep(0.1)
            ok = process.returncode == 0
            self._gpu_probe_cache = ok
            return ok
        except Exception:
            return False

    def resolve_engine(self, device_mode, stop_event=None):
        if device_mode == "cpu":
            return "cpu", "cpu"
        if device_mode == "gpu":
            if self.probe_gpu_engine("gpu", stop_event):
                return "gpu", "gpu:0"
            return None, None
        if self.probe_gpu_engine("gpu", stop_event):
            return "gpu", "gpu:0"
        return "cpu", "cpu"

    # ------------------------------------------------------------------
    # 批量启动
    # ------------------------------------------------------------------
    def _set_inputs_enabled(self, enabled: bool):
        state = "normal" if enabled else "disabled"
        for button in (self.add_button, self.remove_button, self.clear_button):
            if button is not None:
                button.config(state=state)

    def _set_running(self, running: bool):
        self.running = running
        if running:
            self.start_button.config(state="disabled", text="处理中……")
            self.stop_button.config(state="normal")
            self.open_button.config(state="disabled")
            self.status_label.configure(foreground=self.colors["accent"])
        else:
            self.start_button.config(state="normal", text="▶  开始处理")
            self.stop_button.config(state="disabled")
            self.status_label.configure(foreground=self.colors["accent"])
        self._set_inputs_enabled(not running)

        cfg_state = "disabled" if running else "readonly"
        btn_state = "disabled" if running else "normal"
        self.preset_combo.config(state=cfg_state)
        self.save_cfg_button.config(state=btn_state)
        self.reset_cfg_button.config(state=btn_state)

    def stop_batch(self):
        if not self.running or self.stop_event.is_set():
            return
        self.was_stopped = True
        self.stop_event.set()
        self.stop_button.config(state="disabled")
        self.status_var.set("正在中止……")
        self.status_label.configure(foreground="#b45309")
        self.progress_info_var.set("正在终止当前引擎进程，请稍候……")
        self.flush_log()
        self.log_text.insert("end", "\n[用户请求中止处理]\n")
        self.log_text.see("end")

    def _build_jobs(self, out_dir: Path):
        jobs = []
        used = set()
        # Windows 单个路径上限 260 字符，引擎派生的 .ocr.json 比 .pdf 还长 5 个字符。
        # Anna's Archive 这类超长文件名若不截断，PDF 保存会直接失败（识别完却无产物）。
        max_base = 255 - len(str(out_dir)) - 12
        for src in self.files:
            base = src.stem + "_OCR"
            if len(base) > max_base:
                base = src.stem[: max(1, max_base - 4)] + "_OCR"
            out = out_dir / f"{base}.pdf"
            n = 2
            while str(out.resolve()).lower() in used or out.resolve() == src.resolve():
                out = out_dir / f"{base}_{n}.pdf"
                n += 1
            used.add(str(out.resolve()).lower())
            jobs.append((src, out))
        return jobs

    def start_batch(self):
        if self.running:
            return

        if not self.files:
            messagebox.showwarning("没有输入文件", "请先添加一个或多个 PDF 文件。")
            return

        out_text = self.out_dir_var.get().strip()
        if not out_text:
            out_text = str(self.files[0].parent)
            self.out_dir_var.set(out_text)
        out_dir = Path(out_text)

        try:
            out_dir.mkdir(parents=True, exist_ok=True)
            probe = out_dir / ".deepseekocr_write_test"
            probe.write_text("ok", encoding="utf-8")
            probe.unlink()
        except Exception as exc:
            messagebox.showerror(
                "输出目录不可写",
                f"无法写入输出目录：\n{out_dir}\n\n{exc}",
            )
            return

        try:
            start_page = int(self.start_var.get())
            if start_page < 1:
                raise ValueError
        except ValueError:
            messagebox.showerror("页码错误", "起始页必须是大于等于 1 的整数。")
            return

        end_text = self.end_var.get().strip()
        if end_text:
            try:
                end_page = int(end_text)
                if end_page < start_page:
                    raise ValueError
            except ValueError:
                messagebox.showerror("页码错误", "结束页必须是大于等于起始页的整数。")
                return
        else:
            end_page = None

        try:
            dpi = int(self.dpi_var.get())
            if dpi <= 0:
                raise ValueError
        except ValueError:
            messagebox.showerror("DPI 错误", "DPI 必须是正整数。")
            return

        deepseek_mode = self.deepseek_var.get()
        api_key = self.api_key_var.get().strip()
        device_mode = self.device_var.get()
        quality_key = QUALITY_LABEL_TO_KEY.get(
            self.quality_var.get(), DEFAULT_PROFILE_KEY
        )

        if deepseek_mode != "off" and not api_key:
            if not os.environ.get("DEEPSEEK_API_KEY"):
                messagebox.showwarning(
                    "缺少 API Key",
                    "当前选择了 DeepSeek 校对，但没有填写 API Key。\n\n"
                    "请填写 API Key，或者在系统环境变量中设置 DEEPSEEK_API_KEY。",
                )
                return

        jobs = self._build_jobs(out_dir)

        # 重置界面
        self.log_text.delete("1.0", "end")
        for item in self.page_tree.get_children():
            self.page_tree.delete(item)
        for item in self.batch_tree.get_children():
            self.batch_tree.delete(item)

        self.batch = []
        for idx, (src, out) in enumerate(jobs):
            self.batch.append({
                "src": str(src), "out": str(out), "pages_total": 0,
                "pages_done": 0, "lines": 0, "chars": 0, "lowconf": 0,
                "seconds": None, "status": "排队中",
            })
            self.batch_tree.insert(
                "", "end", iid=str(idx),
                values=(idx + 1, src.name, "-", "-", "-", "-", "-", "排队中"),
                tags=("odd",) if idx % 2 == 0 else ("even",),
            )

        self.emit_txt = bool(self.txt_var.get())
        self.emit_json = bool(self.json_var.get())

        self.current_index = None
        self.total_pages = 0
        self.expected_pages = 0
        self.done_pages = 0
        self.sum_lines = 0
        self.sum_chars = 0
        self.sum_lowconf = 0
        self.page_times = []
        self.progress.configure(maximum=100, value=0)
        self.percent_var.set("")
        self.progress_info_var.set("正在选择计算引擎……")
        self.summary_var.set(f"队列共 {len(jobs)} 个文件")
        self.status_var.set("正在准备引擎……")
        self.batch_started_at = time.perf_counter()

        self.stop_event.clear()
        self.was_stopped = False
        self._close_after_stop = False
        self._set_running(True)
        self.notebook.select(self.page_tab)

        thread = threading.Thread(
            target=self.batch_worker,
            args=(
                jobs, start_page, end_page, dpi, self.ocr_var.get(), device_mode,
                deepseek_mode, api_key, self.remove_ocr_var.get(),
                quality_key, self.emit_txt, self.emit_json, self.stop_event,
            ),
            daemon=True,
        )
        thread.start()

    # ------------------------------------------------------------------
    # 后台批处理
    # ------------------------------------------------------------------
    @staticmethod
    def resolve_cache_dir(out_dir: Path) -> Path:
        candidates = []
        local = os.environ.get("LOCALAPPDATA")
        if local:
            candidates.append(Path(local) / "DeepSeekOCR" / "paddlex_cache")
        candidates.append(Path(out_dir) / ".deepseekocr_cache")
        candidates.append(Path(tempfile.gettempdir()) / "DeepSeekOCR_paddlex_cache")

        errors = []
        for candidate in candidates:
            try:
                (candidate / "tmp").mkdir(parents=True, exist_ok=True)
                probe = candidate / "write_test.tmp"
                probe.write_text("ok", encoding="utf-8")
                probe.unlink()
                return candidate
            except Exception as exc:  # noqa: BLE001
                errors.append(f"{candidate}: {exc}")

        raise RuntimeError(
            "找不到可写的缓存目录（程序不需要管理员权限，但至少需要一个可写目录）：\n"
            + "\n".join(errors)
        )

    def batch_worker(
        self, jobs, start_page, end_page, dpi, ocr_model, device_mode,
        deepseek_mode, api_key, remove_ocr, quality_key, want_txt, want_json,
        stop_event,
    ):
        try:
            if device_mode != "cpu":
                self.log_queue.put(("status", "正在检测 NVIDIA GPU……"))

            engine_mode, device = self.resolve_engine(device_mode, stop_event)
            if engine_mode is None:
                raise RuntimeError(
                    "NVIDIA GPU 不可用。请检查显卡驱动，或把“计算设备”改为"
                    "“自动选择/CPU”后重试。"
                )
            if stop_event.is_set():
                self.log_queue.put(("batch_done", None))
                return

            command, _ = self.get_engine_command(engine_mode)

            env = os.environ.copy()
            env["PYTHONUTF8"] = "1"
            env["PYTHONIOENCODING"] = "utf-8"

            cache_dir = self.resolve_cache_dir(Path(jobs[0][1]).parent)
            env["PADDLE_PDX_CACHE_HOME"] = str(cache_dir)

            # 不把 API Key 放进命令行，避免出现在进程列表里
            if api_key:
                env["DEEPSEEK_API_KEY"] = api_key

            engine_name = {
                "cpu": "CPU",
                "gpu": "NVIDIA GPU（20/30/40/50 系）",
            }.get(engine_mode, engine_mode)

            self.log_queue.put(("status", f"使用 {engine_name} 引擎"))
            self.log_queue.put(("log", (
                f"计算引擎：{engine_name}\n"
                f"计算设备：{device}\n"
                f"输出目录：{Path(jobs[0][1]).parent}\n"
                f"缓存目录：{cache_dir}\n"
                f"待处理文件：{len(jobs)} 个\n\n"
            )))

            for idx, (src, out) in enumerate(jobs):
                if stop_event.is_set():
                    break

                self.log_queue.put(("file_start", {
                    "index": idx, "src": str(src), "out": str(out),
                }))

                args = command + [
                    str(src), str(out),
                    "--start", str(start_page),
                    "--dpi", str(dpi),
                    "--ocr", ocr_model,
                    "--device", device,
                    "--deepseek", deepseek_mode,
                    "--quality", quality_key,
                    "--models-dir", str(MODELS_DIR),
                ]
                if end_page is not None:
                    args.extend(["--end", str(end_page)])
                if remove_ocr:
                    args.append("--remove-ocr")
                else:
                    args.append("--no-remove-ocr")
                if not want_txt:
                    args.extend(["--txt-out", "NUL"])
                if not want_json:
                    args.extend(["--json-out", "NUL"])

                try:
                    code = run_engine(
                        args, env,
                        lambda text: self.log_queue.put(("log", text + "\n")),
                        stop_event=stop_event,
                    )
                except Exception as exc:  # noqa: BLE001
                    self.log_queue.put(("log", f"[启动引擎失败] {exc}\n"))
                    code = -1

                self.log_queue.put(("file_done", {"index": idx, "code": code}))

                if stop_event.is_set():
                    break

            self.log_queue.put(("batch_done", None))

        except Exception:
            self.log_queue.put(("exception", traceback.format_exc()))

    # ------------------------------------------------------------------
    # 队列 / 解析
    # ------------------------------------------------------------------
    def poll_log_queue(self):
        try:
            while True:
                message_type, data = self.log_queue.get_nowait()

                if message_type == "log":
                    self.handle_engine_line(data)
                    continue

                self.flush_log()

                if message_type == "status":
                    if not self.stop_event.is_set():
                        self.status_var.set(data)
                elif message_type == "file_start":
                    self.on_file_start(data)
                elif message_type == "file_done":
                    self.on_file_done(data)
                elif message_type == "batch_done":
                    self.finish_batch()
                elif message_type == "exception":
                    self.finish_exception(data)

        except queue.Empty:
            pass

        self.flush_log()
        self.root.after(120, self.poll_log_queue)

    def flush_log(self):
        pending = getattr(self, "_pending_log", None)
        if not pending:
            return
        self.log_text.insert("end", "".join(pending))
        pending.clear()

        # 长时间运行时限一下日志行数，避免 Text 控件越来越慢
        try:
            line_count = int(self.log_text.index("end-1c").split(".")[0])
            if line_count > 5000:
                self.log_text.delete("1.0", "1000.0")
        except (ValueError, tk.TclError):
            pass
        self.log_text.see("end")

    def handle_engine_line(self, line: str):
        text = line.rstrip("\r\n")
        if not text:
            self._pending_log.append("\n")
            return

        if not self.emit_txt and text.startswith("OCR TXT："):
            text = "OCR TXT：未生成（已按设置关闭）"
        if not self.emit_json and text.startswith("OCR JSON："):
            text = "OCR JSON：未生成（已按设置关闭）"

        self._pending_log.append(text + "\n")
        self.parse_engine_line(text)

    def parse_engine_line(self, text: str):
        m = re.match(r"^PDF 共\s*(\d+)\s*页", text)
        if m:
            self.total_pages = int(m.group(1))
            if self.current_index is not None:
                self._update_batch_row(self.current_index, pages_total=self.total_pages)
            return

        m = re.match(r"^本次处理：第\s*(\d+)\s*-\s*(\d+)\s*页", text)
        if m:
            self.range_start = int(m.group(1))
            self.range_end = int(m.group(2))
            self.expected_pages = self.range_end - self.range_start + 1
            self.percent_var.set(
                f"文件 {self.current_index + 1}/{len(self.batch)} · 0%"
            )
            return

        m = re.match(r"^第\s*(\d+)\s*/\s*(\d+)\s*页$", text)
        if m:
            page = int(m.group(1))
            total = int(m.group(2))
            self.current_page = page
            self.pending_page = {"page": page}
            self.status_var.set(
                f"文件 {self.current_index + 1}/{len(self.batch)}：正在处理第 {page}/{total} 页"
            )
            return

        m = re.match(
            r"^PaddleOCR：\s*(\d+)\s*行\s*/\s*(\d+)\s*字；低置信度：\s*(\d+)\s*行",
            text,
        )
        if m:
            self.pending_page.update({
                "lines": int(m.group(1)),
                "chars": int(m.group(2)),
                "lowconf": int(m.group(3)),
            })
            return

        m = re.match(r"^逻辑段落：\s*(\d+)", text)
        if m:
            self.pending_page["paras"] = int(m.group(1))
            return

        m = re.match(r"^本页 OCR 耗时：\s*([\d.]+)\s*秒", text)
        if m:
            self.complete_page(float(m.group(1)))
            return

        m = re.match(r"^需要调用 DeepSeek 的批次：\s*(\d+)", text)
        if m:
            batches = int(m.group(1))
            self.status_var.set(
                f"文件 {self.current_index + 1}/{len(self.batch)}："
                f"DeepSeek 校对中（{batches} 批）……"
            )
            self.progress_info_var.set("逐页识别完成，正在 DeepSeek 批量校对")
            return

        if text.startswith("正在写入 PDF 文字层"):
            self.status_var.set(
                f"文件 {self.current_index + 1}/{len(self.batch)}：正在写入 PDF 文字层……"
            )
            self.progress_info_var.set("识别与校对完成，正在生成成品 PDF")
            return

        if text.startswith("OCR 完成"):
            self.status_var.set(
                f"文件 {self.current_index + 1}/{len(self.batch)}：PDF 已生成"
            )
            return

    def complete_page(self, elapsed: float):
        info = self.pending_page
        page = info.get("page", self.current_page)
        lines = info.get("lines", 0)
        chars = info.get("chars", 0)
        lowconf = info.get("lowconf", 0)
        paras = info.get("paras", 0)

        self.done_pages += 1
        self.page_times.append(elapsed)
        self.sum_lines += lines
        self.sum_chars += chars
        self.sum_lowconf += lowconf

        values = (f"第 {page} 页", f"{elapsed:.1f}", lines, chars, lowconf, paras)
        tags = ["odd" if self.done_pages % 2 == 1 else "even"]
        if lowconf > 0:
            tags.append("warn")
        self.page_tree.insert("", "end", values=values, tags=tuple(tags))
        self.page_tree.yview_moveto(1.0)

        expected = self.expected_pages or self.done_pages
        pct = min(100.0, self.done_pages / max(1, expected) * 100)
        self.progress.configure(value=pct)

        avg = sum(self.page_times) / len(self.page_times)
        remaining = max(0, expected - self.done_pages)
        eta = f" · 预计剩余 {format_duration(avg * remaining)}" if remaining else ""
        self.progress_info_var.set(
            f"第 {self.done_pages}/{expected} 页 · 平均 {avg:.1f}s/页{eta}"
        )
        self.percent_var.set(
            f"文件 {self.current_index + 1}/{len(self.batch)} · {pct:.0f}%"
        )

        file_elapsed = time.perf_counter() - self.file_started_at
        self.summary_var.set(
            f"当前文件：{self.sum_lines} 行 / {self.sum_chars} 字 / "
            f"低置信度 {self.sum_lowconf} 行 · 已用时 {format_duration(file_elapsed)}"
        )

        if self.current_index is not None:
            self._update_batch_row(
                self.current_index,
                pages_done=self.done_pages,
                pages_total=expected,
                lines=self.sum_lines,
                chars=self.sum_chars,
                lowconf=self.sum_lowconf,
                seconds=file_elapsed,
                status="处理中",
            )

    def on_file_start(self, data):
        idx = int(data["index"])
        self.current_index = idx
        self.current_page = None
        self.pending_page = {}
        self.total_pages = 0
        self.expected_pages = 0
        self.done_pages = 0
        self.sum_lines = 0
        self.sum_chars = 0
        self.sum_lowconf = 0
        self.page_times = []
        self.file_started_at = time.perf_counter()

        for item in self.page_tree.get_children():
            self.page_tree.delete(item)

        self.progress.configure(value=0)
        self.percent_var.set(f"文件 {idx + 1}/{len(self.batch)} · 0%")
        self.progress_info_var.set("正在加载模型 / 渲染第 1 页……")
        self.status_var.set(
            f"文件 {idx + 1}/{len(self.batch)}：{Path(data['src']).name}"
        )
        self.status_label.configure(foreground=self.colors["accent"])
        self.summary_var.set(f"队列共 {len(self.batch)} 个文件，正在处理第 {idx + 1} 个")
        self.notebook.select(self.page_tab)
        if idx == 0:
            self.root.after(150, self._scroll_to_progress)

        self.batch_tree.selection_set(str(idx))
        self.batch_tree.see(str(idx))
        self._update_batch_row(idx, status="处理中")

        self.log_text.insert(
            "end",
            f"\n========== 文件 {idx + 1}/{len(self.batch)}："
            f"{Path(data['src']).name} ==========\n",
        )
        self.log_text.see("end")

    def on_file_done(self, data):
        idx = int(data["index"])
        code = int(data["code"])
        elapsed = time.perf_counter() - self.file_started_at
        ok = code == 0
        aborted = (not ok) and (
            code == STOP_EXIT_CODE or self.stop_event.is_set()
        )

        if aborted:
            status = "已中止"
        elif ok:
            status = "完成"
        else:
            status = f"失败({code})"

        self._update_batch_row(
            idx, seconds=elapsed, status=status,
            pages_done=self.done_pages, pages_total=self.expected_pages or self.total_pages,
        )
        if ok:
            tags = ("ok",)
        elif aborted:
            tags = ("warn",)
        else:
            tags = ("fail",)
        self.batch_tree.item(str(idx), tags=tags)

        if ok:
            self.status_var.set(
                f"文件 {idx + 1}/{len(self.batch)} 完成（{format_duration(elapsed)}）"
            )
            self.status_label.configure(foreground=self.colors["accent"])
            self.progress.configure(value=100)
            self.progress_info_var.set(
                f"文件 {idx + 1}/{len(self.batch)} 已完成，准备下一个……"
            )
        elif aborted:
            self.status_var.set(
                f"文件 {idx + 1}/{len(self.batch)} 已中止"
            )
            self.status_label.configure(foreground="#b45309")
            self.progress_info_var.set("已中止当前文件，正在收尾……")
        else:
            self.status_var.set(
                f"文件 {idx + 1}/{len(self.batch)} 失败（返回代码 {code}），继续下一个"
            )
            self.status_label.configure(foreground=self.colors["danger"])
            self.progress_info_var.set(
                f"文件 {idx + 1}/{len(self.batch)} 已结束，准备下一个……"
            )

    def _update_batch_row(self, idx, **fields):
        record = self.batch[idx]
        record.update(fields)

        pages = "-"
        if record.get("pages_total"):
            pages = f"{record.get('pages_done', 0)}/{record['pages_total']}"
        seconds = record.get("seconds")
        elapsed = format_duration(seconds) if seconds is not None else "-"
        values = (
            idx + 1,
            Path(record["src"]).name,
            pages,
            record.get("lines") or "-",
            record.get("chars") or "-",
            record.get("lowconf") if record.get("lowconf") not in (None, 0) else "-",
            elapsed,
            record.get("status", ""),
        )
        try:
            self.batch_tree.item(str(idx), values=values)
        except tk.TclError:
            pass

    def finish_batch(self):
        stopped = self.stop_event.is_set() or self.was_stopped

        if stopped:
            for idx, record in enumerate(self.batch):
                if record.get("status") in ("排队中", "处理中"):
                    record["status"] = "未处理"
                    self._update_batch_row(idx, status="未处理")
                    self.batch_tree.item(str(idx), tags=("muted",))

        self._set_running(False)
        self.open_button.config(state="normal")

        total_elapsed = time.perf_counter() - self.batch_started_at
        ok = sum(1 for record in self.batch if record.get("status") == "完成")
        failed = sum(1 for record in self.batch
                     if str(record.get("status", "")).startswith("失败"))
        skipped = sum(1 for record in self.batch if record.get("status") == "未处理")
        aborted = sum(1 for record in self.batch if record.get("status") == "已中止")

        self.summary_var.set(
            f"共 {len(self.batch)} 个文件 · 总用时 {format_duration(total_elapsed)}"
        )
        self.notebook.select(self.batch_tab)
        self.root.after(100, self._scroll_to_progress)

        if stopped:
            self.status_var.set(f"已中止（完成 {ok} / 未处理 {skipped}）")
            self.status_label.configure(foreground="#b45309")
            self.progress_info_var.set(
                f"已中止：完成 {ok} 个，已中止 {aborted} 个，"
                f"失败 {failed} 个，未处理 {skipped} 个"
            )
            if self._close_after_stop:
                self.root.destroy()
                return
            messagebox.showinfo(
                "已中止",
                f"处理已中止。\n\n完成：{ok} 个\n已中止：{aborted} 个\n"
                f"失败：{failed} 个\n未处理：{skipped} 个\n\n"
                f"输出目录：{self.out_dir_var.get()}",
            )
            return

        self.progress.configure(value=100)
        self.percent_var.set("100%")
        self.progress_info_var.set(f"全部结束：成功 {ok} 个，失败 {failed} 个")
        self.status_var.set(f"批量处理完成（{format_duration(total_elapsed)}）")
        self.status_label.configure(foreground=self.colors["accent"])

        if self._close_after_stop:
            self.root.destroy()
            return

        if ok == 0:
            messagebox.showerror(
                "批量处理失败",
                f"所有文件都处理失败（{failed} 个）。\n\n"
                "请切换到「运行日志」查看原因。",
            )
        else:
            messagebox.showinfo(
                "批量处理完成",
                f"成功：{ok} 个\n失败：{failed} 个\n"
                f"总用时：{format_duration(total_elapsed)}\n\n"
                f"输出目录：{self.out_dir_var.get()}",
            )

    def finish_exception(self, error_text):
        self._set_running(False)
        self.status_var.set("程序异常")
        self.status_label.configure(foreground=self.colors["danger"])
        self.progress_info_var.set("程序异常，请查看运行日志")

        for idx, record in enumerate(self.batch):
            if record.get("status") == "排队中":
                record["status"] = "未处理"
                self._update_batch_row(idx, status="未处理")
                self.batch_tree.item(str(idx), tags=("muted",))

        self.flush_log()
        self.log_text.insert("end", "\n\n========== 程序异常 ==========\n")
        self.log_text.insert("end", error_text)
        self.log_text.see("end")
        self.notebook.select(self.log_tab)

        if self._close_after_stop:
            self.root.destroy()
            return

        last_line = error_text.strip().splitlines()[-1] if error_text.strip() else "未知错误"
        messagebox.showerror(
            "无法开始处理",
            f"{last_line}\n\n详细错误信息已经显示在运行日志中。",
        )

    def on_close(self):
        if self.running:
            if not messagebox.askyesno(
                "确认退出", "任务正在运行。要中止处理并退出吗？"
            ):
                return
            self._close_after_stop = True
            self.stop_batch()
            return
        self.root.destroy()


def main():
    try:
        import ctypes
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        pass

    root = tk.Tk()
    OCRGUI(root)
    root.mainloop()


if __name__ == "__main__":
    main()
