# -*- coding: utf-8 -*-
"""NVIDIA GPU 引擎入口：由 GUI 以子进程方式调用，或可直接命令行运行。

使用官方 paddlepaddle-gpu 3.3.1 @ cu129，单 wheel 覆盖 sm_75/80/86/89/120，
即 RTX 20/30/40/50 系全部消费级显卡。集显/无驱动用户由 GUI 调度 CPU 引擎。
"""
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_HERE)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from src.ocr_engine import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
