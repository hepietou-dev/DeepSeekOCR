# -*- coding: utf-8 -*-
"""CPU 引擎入口：由 GUI 以子进程方式调用，或可直接命令行运行。"""
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_HERE)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from src.ocr_engine import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
