# -*- coding: utf-8 -*-
"""
DeepSeek + PaddleOCR + PyMuPDF
Searchable PDF OCR v2.0.2

在原 v7.1（CPU 版，运行良好）基础上扩展而来，新增：
  1. 支持 CPU 与 NVIDIA GPU（官方 cu129 单包覆盖 20/30/40/50 系，sm_75/80/86/89/120）；
     运行时由 GUI 探测选择，本引擎内提供 auto/cpu/gpu:0 设备解析。
  2. 竖排繁体自动识别：多数行框高 > 宽且存在多列时，自动切换为
     "从右到左、列内从上到下"的竖排列序。
  3. 输出 PDF 质量/体积预设档位（--quality）：original / high / balanced / compact。
  4. 模型目录可通过 --models-dir 指定（打包后由 GUI 传入，避免重复内置模型）。

保持不变（与原 v7.1 完全一致的核心逻辑）：
  - PaddleOCR 识别 + DeepSeek 单字符级校对框架；
  - DeepSeek 强制关闭 thinking，按多页批量复核，默认只复核低置信度行；
  - 按视觉行写入 PDF 隐形文字层，逻辑段落重建；
  - 处理前清理已有 OCR / PDF 文字层（默认开启，可 --no-remove-ocr 关闭）。

依赖：
    pip install pymupdf paddleocr
    PaddlePaddle 按你的平台/版本安装（CPU 或 GPU）。

DeepSeek：
    设置环境变量 DEEPSEEK_API_KEY，或使用 --api-key。
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Any, Iterable

import pymupdf as fitz

from src.pdf_quality import (
    PROFILES,
    QualityProfile,
    get_profile,
)


# -----------------------------
# Data model
# -----------------------------

@dataclass
class OCRLine:
    line_id: int
    text: str
    score: float
    bbox_px: tuple[float, float, float, float]
    bbox_pt: tuple[float, float, float, float] | None = None


# -----------------------------
# Text normalization
# -----------------------------

_CJK = r"\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff"
_CJK_RE = re.compile(rf"[{_CJK}]")
_CN_PUNC = "，。！？；：、”“‘’（）【】《》〈〉「」『』〔〕…—–·"


def normalize_ocr_text(text: str) -> str:
    """Light cleanup of OCR artifacts without rewriting content."""
    if not text:
        return ""

    text = text.replace("\u3000", " ")
    text = text.replace("\r", "").replace("\n", "")

    text = re.sub(
        rf"(?<=[{_CJK}])\s+(?=[{_CJK}{re.escape(_CN_PUNC)}])",
        "",
        text,
    )
    text = re.sub(
        rf"(?<=[{_CJK}{re.escape(_CN_PUNC)}])\s+(?=[{_CJK}])",
        "",
        text,
    )
    text = re.sub(rf"(?<=[{re.escape(_CN_PUNC)}])\s+", "", text)
    text = re.sub(rf"\s+(?=[{re.escape(_CN_PUNC)}])", "", text)
    text = re.sub(rf"(?<=[{_CJK}])\s+(?=\d)", "", text)
    text = re.sub(rf"(?<=\d)\s+(?=[{_CJK}])", "", text)

    return text.strip()


def join_visual_lines(a: str, b: str) -> str:
    """Join two wrapped visual lines into one logical paragraph string."""
    if not a:
        return b
    if not b:
        return a

    if re.search(r"[A-Za-z0-9]$", a) and re.match(r"^[A-Za-z0-9]", b):
        return a + " " + b

    return a + b


# -----------------------------
# Existing OCR / text-layer cleanup
# -----------------------------

_PDF_WS = b" \t\r\n\x0c\x00"
_PDF_DELIMS = b" \t\r\n\x0c\x00%()<>[]{}/"


def _pdf_tokenize(data: bytes):
    """
    Lightweight PDF content-stream tokenizer.

    We only need enough lexical awareness to avoid mistaking strings/comments
    for PDF operators while locating BT / ET / Tr. Literal strings and arrays
    are treated as opaque units for this purpose.
    """
    n = len(data)
    i = 0

    while i < n:
        c = data[i]

        if c in _PDF_WS:
            i += 1
            continue

        if c == 37:  # % comment
            j = data.find(b"\n", i + 1)
            i = n if j < 0 else j + 1
            continue

        if c == 40:  # (...) literal string
            start = i
            i += 1
            depth = 1
            while i < n and depth:
                if data[i] == 92:  # backslash escape
                    i += 2
                    continue
                if data[i] == 40:
                    depth += 1
                elif data[i] == 41:
                    depth -= 1
                i += 1
            yield "opaque", data[start:i], start, i
            continue

        if c == 60 and i + 1 < n and data[i + 1] == 60:
            yield "opaque", b"<<", i, i + 2
            i += 2
            continue

        if c == 62 and i + 1 < n and data[i + 1] == 62:
            yield "opaque", b">>", i, i + 2
            i += 2
            continue

        if c == 60:  # <...> hex string
            start = i
            j = data.find(b">", i + 1)
            i = n if j < 0 else j + 1
            yield "opaque", data[start:i], start, i
            continue

        if c == 91:  # [...] array
            start = i
            i += 1
            depth = 1
            while i < n and depth:
                if data[i] == 37:
                    j = data.find(b"\n", i + 1)
                    i = n if j < 0 else j + 1
                    continue
                if data[i] == 40:
                    i += 1
                    sdepth = 1
                    while i < n and sdepth:
                        if data[i] == 92:
                            i += 2
                            continue
                        if data[i] == 40:
                            sdepth += 1
                        elif data[i] == 41:
                            sdepth -= 1
                        i += 1
                    continue
                if data[i] == 91:
                    depth += 1
                elif data[i] == 93:
                    depth -= 1
                i += 1
            yield "opaque", data[start:i], start, i
            continue

        # PDF name /F0: the slash starts a name token.
        if c == 47:
            start = i
            i += 1
            while i < n and data[i] not in _PDF_DELIMS:
                i += 1
            yield "token", data[start:i], start, i
            continue

        start = i
        while i < n and data[i] not in _PDF_DELIMS:
            i += 1
        if i > start:
            yield "token", data[start:i], start, i
        else:
            i += 1


def _remove_text_blocks_from_stream(
    data: bytes,
    *,
    invisible_only: bool,
) -> tuple[bytes, int]:
    """Remove BT...ET text blocks from a PDF content stream."""
    tokens = list(_pdf_tokenize(data))
    remove_ranges: list[tuple[int, int]] = []

    bt_start: int | None = None
    has_invisible_mode = False
    prev_token: bytes | None = None

    for kind, token, start, end in tokens:
        if kind != "token":
            continue

        if token == b"BT" and bt_start is None:
            bt_start = start
            has_invisible_mode = False
            prev_token = None
            continue

        if token == b"ET" and bt_start is not None:
            if not invisible_only or has_invisible_mode:
                remove_ranges.append((bt_start, end))
            bt_start = None
            has_invisible_mode = False
            prev_token = None
            continue

        if bt_start is not None:
            if token == b"Tr" and prev_token in {
                b"3", b"+3", b"3.0", b"3.00", b"3.000"
            }:
                has_invisible_mode = True
            prev_token = token

    if not remove_ranges:
        return data, 0

    out = bytearray()
    pos = 0
    for start, end in remove_ranges:
        out.extend(data[pos:start])
        pos = end
    out.extend(data[pos:])

    return bytes(out), len(remove_ranges)


def strip_existing_ocr_text(page: fitz.Page) -> dict[str, int | bool]:
    """
    Remove an existing OCR/text layer without rasterizing the page.

    Returns statistics used by the GUI / console log.
    """
    existing_text = page.get_text("text").strip()
    existing_text_chars = len(existing_text)
    has_images = bool(page.get_images(full=True))

    stats = {
        "existing_text_chars": existing_text_chars,
        "has_images": has_images,
        "removed_invisible_blocks": 0,
        "removed_all_text_blocks": 0,
        "remaining_text_chars": existing_text_chars,
    }

    if not existing_text:
        return stats

    try:
        page.clean_contents()
    except Exception:
        pass

    contents = page.get_contents()
    if not contents:
        return stats

    total_removed = 0
    for xref in page.get_contents():
        try:
            stream = page.parent.xref_stream(xref)
            if not stream:
                continue
            new_stream, removed = _remove_text_blocks_from_stream(
                stream,
                invisible_only=True,
            )
            if removed:
                page.parent.update_stream(xref, new_stream)
                total_removed += removed
        except Exception:
            continue

    stats["removed_invisible_blocks"] = total_removed

    try:
        page.clean_contents()
    except Exception:
        pass

    remaining = page.get_text("text").strip()
    stats["remaining_text_chars"] = len(remaining)

    if remaining and has_images:
        total_removed_all = 0
        for xref in page.get_contents():
            try:
                stream = page.parent.xref_stream(xref)
                if not stream:
                    continue
                new_stream, removed = _remove_text_blocks_from_stream(
                    stream,
                    invisible_only=False,
                )
                if removed:
                    page.parent.update_stream(xref, new_stream)
                    total_removed_all += removed
            except Exception:
                continue

        stats["removed_all_text_blocks"] = total_removed_all

        try:
            page.clean_contents()
        except Exception:
            pass

        stats["remaining_text_chars"] = len(page.get_text("text").strip())

    return stats


# -----------------------------
# PaddleOCR compatibility helpers
# -----------------------------


def _get_field(obj: Any, name: str, default: Any = None) -> Any:
    if obj is None:
        return default

    if isinstance(obj, dict):
        if name in obj:
            return obj[name]
        nested = obj.get("res")
        if isinstance(nested, dict) and name in nested:
            return nested[name]

    value = getattr(obj, name, None)
    if value is not None:
        return value

    nested = getattr(obj, "res", None)
    if isinstance(nested, dict):
        return nested.get(name, default)
    nested_value = getattr(nested, name, None)
    if nested_value is not None:
        return nested_value

    return default


def _to_list(x: Any) -> list[Any]:
    if x is None:
        return []
    try:
        return list(x)
    except TypeError:
        return [x]


def _poly_to_bbox(poly: Any) -> tuple[float, float, float, float]:
    try:
        p = poly.tolist()
    except Exception:
        p = poly

    if isinstance(p, (list, tuple)) and len(p) == 4 and all(
        isinstance(v, (int, float)) for v in p
    ):
        x0, y0, x1, y1 = map(float, p)
        return (min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1))

    pts: list[tuple[float, float]] = []
    for pt in p or []:
        try:
            pts.append((float(pt[0]), float(pt[1])))
        except Exception:
            pass

    if not pts:
        return (0.0, 0.0, 0.0, 0.0)

    xs = [p[0] for p in pts]
    ys = [p[1] for p in pts]
    return (min(xs), min(ys), max(xs), max(ys))


def _cluster_metadata_rows(lines: list[OCRLine]) -> list[list[OCRLine]]:
    if not lines:
        return []

    heights = [max(1.0, r.bbox_px[3] - r.bbox_px[1]) for r in lines]
    median_h = sorted(heights)[len(heights) // 2]
    row_tol = median_h * 0.60

    seeds = sorted(lines, key=lambda r: ((r.bbox_px[1] + r.bbox_px[3]) / 2, r.bbox_px[0]))
    rows: list[list[OCRLine]] = []
    row_centers: list[float] = []

    for line in seeds:
        cy = (line.bbox_px[1] + line.bbox_px[3]) / 2
        best_idx = None
        best_dist = float("inf")
        for i, rc in enumerate(row_centers):
            d = abs(cy - rc)
            if d <= row_tol and d < best_dist:
                best_idx = i
                best_dist = d
        if best_idx is None:
            rows.append([line])
            row_centers.append(cy)
        else:
            rows[best_idx].append(line)
            row_centers[best_idx] = sum(
                (r.bbox_px[1] + r.bbox_px[3]) / 2 for r in rows[best_idx]
            ) / len(rows[best_idx])

    paired = sorted(zip(row_centers, rows), key=lambda x: x[0])
    ordered_rows = []
    for _, row in paired:
        row.sort(key=lambda r: (r.bbox_px[0], r.bbox_px[1]))
        ordered_rows.append(row)
    return ordered_rows


def _metadata_reading_order(lines: list[OCRLine]) -> list[OCRLine]:
    ordered: list[OCRLine] = []
    for row in _cluster_metadata_rows(lines):
        ordered.extend(row)
    for i, item in enumerate(ordered, 1):
        item.line_id = i
    return ordered


def _should_use_metadata_order(lines: list[OCRLine]) -> bool:
    if len(lines) < 18:
        return False
    avg_len = sum(len(r.text) for r in lines) / max(1, len(lines))
    median_len = sorted(len(r.text) for r in lines)[len(lines) // 2]
    return median_len <= 16 or avg_len <= 13


# -----------------------------
# Vertical (竖排) layout support
# -----------------------------


def _column_tolerance(lines: list[OCRLine]) -> float:
    """列间距容差：按行框宽度的中位数估算。"""
    widths = [max(1.0, r.bbox_px[2] - r.bbox_px[0]) for r in lines]
    if not widths:
        return 2.0
    return sorted(widths)[len(widths) // 2] * 0.6


def _group_vertical_columns(lines: list[OCRLine]) -> list[list[OCRLine]]:
    """
    把竖排行框按 x 中心分列，列内按 y 从上到下排序；
    列按"从右到左"（x 降序）返回，符合传统竖排阅读顺序。
    """
    if not lines:
        return []

    tol = _column_tolerance(lines)
    indexed = sorted(
        [((r.bbox_px[0] + r.bbox_px[2]) / 2.0, r) for r in lines],
        key=lambda t: t[0],
    )

    groups: list[list[OCRLine]] = []
    group_centers: list[float] = []
    for cx, r in indexed:
        if groups and cx - group_centers[-1] <= tol:
            groups[-1].append(r)
        else:
            groups.append([r])
            group_centers.append(cx)

    result: list[list[OCRLine]] = []
    for col in reversed(groups):  # 右 -> 左
        col.sort(key=lambda r: r.bbox_px[1])
        result.append(col)
    return result


def _detect_vertical_layout(lines: list[OCRLine]) -> bool:
    """
    竖排判定：多数行框"高 > 宽"，且按 x 分簇后存在多列。
    两者同时满足才视为竖排，避免把横排页面误判。
    """
    if len(lines) < 2:
        return False

    tall = sum(
        1
        for r in lines
        if (r.bbox_px[3] - r.bbox_px[1]) > (r.bbox_px[2] - r.bbox_px[0])
    )
    if tall / len(lines) < 0.6:
        return False

    return len(_group_vertical_columns(lines)) >= 2


def _vertical_reading_order(lines: list[OCRLine]) -> list[OCRLine]:
    """竖排阅读顺序：列从右到左，列内从上到下。"""
    ordered: list[OCRLine] = []
    for col in _group_vertical_columns(lines):
        ordered.extend(col)
    for i, item in enumerate(ordered, 1):
        item.line_id = i
    return ordered


def extract_ocr_lines(result: Any) -> list[OCRLine]:
    texts = _to_list(_get_field(result, "rec_texts"))
    scores = _to_list(_get_field(result, "rec_scores"))

    polys = _get_field(result, "rec_polys")
    if polys is None:
        polys = _get_field(result, "dt_polys")
    polys = _to_list(polys)

    boxes = _get_field(result, "rec_boxes")
    boxes = _to_list(boxes)

    n = min(len(texts), len(scores))
    out: list[OCRLine] = []

    for i in range(n):
        text = normalize_ocr_text(str(texts[i]))
        try:
            score = float(scores[i])
        except Exception:
            score = 0.0

        if boxes and i < len(boxes):
            bbox = _poly_to_bbox(boxes[i])
        elif i < len(polys):
            bbox = _poly_to_bbox(polys[i])
        else:
            bbox = (0.0, 0.0, 0.0, 0.0)

        if not text:
            continue
        if not all(math.isfinite(v) for v in bbox):
            continue

        out.append(OCRLine(
            line_id=len(out) + 1,
            text=text,
            score=score,
            bbox_px=bbox,
        ))

    if _detect_vertical_layout(out):
        return _vertical_reading_order(out)

    if _should_use_metadata_order(out):
        return _metadata_reading_order(out)

    out.sort(key=lambda r: (((r.bbox_px[1] + r.bbox_px[3]) / 2), r.bbox_px[0]))
    for i, row in enumerate(out, 1):
        row.line_id = i
    return out


# -----------------------------
# Paragraph reconstruction
# -----------------------------


def reconstruct_paragraphs(lines: list[OCRLine]) -> list[list[OCRLine]]:
    if not lines:
        return []

    if _detect_vertical_layout(lines):
        return _group_vertical_columns(lines)

    if _should_use_metadata_order(lines):
        return _cluster_metadata_rows(lines)

    heights = [max(1.0, r.bbox_px[3] - r.bbox_px[1]) for r in lines]
    median_h = sorted(heights)[len(heights) // 2]
    gap_limit = median_h * 1.65
    indent_jump = median_h * 0.75

    paragraphs: list[list[OCRLine]] = [[lines[0]]]

    for prev, cur in zip(lines, lines[1:]):
        prev_bottom = prev.bbox_px[3]
        cur_top = cur.bbox_px[1]
        vertical_gap = cur_top - prev_bottom
        x_jump = cur.bbox_px[0] - prev.bbox_px[0]

        new_para = vertical_gap > gap_limit

        if x_jump > indent_jump and vertical_gap < gap_limit * 1.25:
            new_para = True

        page_width_guess = max(r.bbox_px[2] for r in lines)
        cur_width = cur.bbox_px[2] - cur.bbox_px[0]
        cur_center = (cur.bbox_px[0] + cur.bbox_px[2]) / 2
        if cur_width < page_width_guess * 0.28 and abs(cur_center - page_width_guess / 2) < page_width_guess * 0.18:
            new_para = True

        if new_para:
            paragraphs.append([cur])
        else:
            paragraphs[-1].append(cur)

    return paragraphs


# -----------------------------
# DeepSeek OCR correction
# -----------------------------

DEEPSEEK_API_URL = "https://api.deepseek.com/chat/completions"
DEEPSEEK_MODEL = "deepseek-flash"

DEEPSEEK_SYSTEM = """
你是中文扫描书籍 OCR 的校对器。
任务只是在已有 OCR 结果中修正“明显的识别错误”，不是改写文本。

严格规则：
1. 只能做单字符替换：一个旧字符替换为一个新字符。
2. 不得增加字符，不得删除字符，不得合并/拆分字符。
3. 不得润色，不得改写，不得把简体改繁体，也不得做标点风格统一。
4. 数字、页码、ISBN、年份、金额、英文、专名必须特别谨慎；不能仅凭“看起来不顺”修改。
5. 只有结合上下文能够明确判断为 OCR 错误时才修改；不确定就不要修改。
6. 单独由 1—3 个数字组成的行通常是页码，禁止修改。
7. candidate=false 的行仅供相邻上下文使用，禁止修改。
8. 不要尝试改变行的顺序；行的顺序已经由程序确定。
9. 返回 JSON，格式必须是：
{
  "edits": [
    {"page": 1, "line": 15, "char": 0, "old": "旧", "new": "新"}
  ]
}
其中 char 从 0 开始，old 必须与输入行中的对应字符完全一致，new 必须恰好一个字符。
""".strip()


def _json_utf8(data: Any) -> bytes:
    return json.dumps(data, ensure_ascii=False).encode("utf-8")


def deepseek_batch_request(batch: list[dict[str, Any]], api_key: str, timeout: int = 120) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    payload = {
        "model": DEEPSEEK_MODEL,
        "messages": [
            {"role": "system", "content": DEEPSEEK_SYSTEM},
            {
                "role": "user",
                "content": (
                    "下面是待校对的 OCR 行。page 是 PDF 页码（1-based），line 是该页行号。\n"
                    "candidate=true 表示允许修改；candidate=false 仅供上下文，禁止修改。\n\n"
                    + json.dumps(batch, ensure_ascii=False, indent=2)
                ),
            },
        ],
        "response_format": {"type": "json_object"},
        "thinking": {"type": "disabled"},
        "reasoning_effort": "none",
        "temperature": 0.1,
        "max_tokens": 1024,
        "stream": False,
    }

    req = urllib.request.Request(
        DEEPSEEK_API_URL,
        data=_json_utf8(payload),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
        },
        method="POST",
    )

    last_error: Exception | None = None
    for attempt in range(4):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read()
            obj = json.loads(raw.decode("utf-8"))
            break
        except urllib.error.HTTPError as exc:
            last_error = exc
            if exc.code not in (429, 500, 502, 503, 504) or attempt >= 3:
                raise
            wait_s = 2 ** attempt
            print(f"  DeepSeek 暂时不可用（HTTP {exc.code}），{wait_s}s 后重试……", file=sys.stderr)
            time.sleep(wait_s)
        except (urllib.error.URLError, TimeoutError) as exc:
            last_error = exc
            if attempt >= 3:
                raise
            wait_s = 2 ** attempt
            print(f"  DeepSeek 网络错误，{wait_s}s 后重试……", file=sys.stderr)
            time.sleep(wait_s)
    else:
        if last_error is not None:
            raise last_error
        raise RuntimeError("DeepSeek 请求失败")

    content = obj["choices"][0]["message"]["content"] or "{}"
    result = json.loads(content)
    edits = result.get("edits", [])
    usage = obj.get("usage", {}) or {}
    return edits if isinstance(edits, list) else [], usage


def validate_and_apply_edits(
    page_batches: dict[int, list[dict[str, Any]]],
    edits: Iterable[dict[str, Any]],
    line_objects: dict[tuple[int, int], OCRLine],
) -> int:
    applied = 0

    for edit in edits:
        if not isinstance(edit, dict):
            continue

        try:
            page_no = int(edit["page"])
            line_no = int(edit["line"])
            char_no = int(edit["char"])
            old = str(edit["old"])
            new = str(edit["new"])
        except Exception:
            continue

        if len(old) != 1 or len(new) != 1 or char_no < 0:
            continue

        line = line_objects.get((page_no, line_no))
        if line is None:
            continue
        if char_no >= len(line.text):
            continue
        if line.text[char_no] != old:
            continue

        if re.fullmatch(r"\d{1,3}", line.text):
            continue

        line.text = line.text[:char_no] + new + line.text[char_no + 1 :]
        applied += 1

    return applied


# -----------------------------
# PDF text / ActualText helpers
# -----------------------------


def add_searchable_text_stream(
    doc: fitz.Document,
    page: fitz.Page,
    paragraphs: list[list[OCRLine]],
    x_scale: float,
    y_scale: float,
) -> int:
    if not paragraphs:
        return 0

    font = fitz.Font("china-s")
    tw = fitz.TextWriter(page.rect)
    inserted_chars = 0

    for para in paragraphs:
        for line in para:
            text = normalize_ocr_text(line.text)
            if not text:
                continue

            x0, y0, x1, y1 = line.bbox_px
            x0_pt = x0 * x_scale
            y0_pt = y0 * y_scale
            x1_pt = x1 * x_scale
            y1_pt = y1 * y_scale
            target_w = max(1.0, x1_pt - x0_pt)
            target_h = max(1.0, y1_pt - y0_pt)

            glyph_box_factor = font.ascender - font.descender
            fontsize_h = target_h / max(0.1, glyph_box_factor)

            natural_w = sum(
                max(0.01, font.text_length(ch, fontsize=fontsize_h))
                for ch in text
            )

            if natural_w > 0:
                width_scale = target_w / natural_w
                fontsize = fontsize_h * width_scale
            else:
                fontsize = fontsize_h

            fontsize = max(4.0, min(36.0, fontsize))

            advances = [
                max(0.01, font.text_length(ch, fontsize=fontsize))
                for ch in text
            ]
            natural_final_w = sum(advances)
            if natural_final_w <= 0:
                continue

            advance_scale = target_w / natural_final_w
            x = x0_pt

            glyph_h = fontsize * glyph_box_factor
            baseline = y0_pt + max(0.0, (target_h - glyph_h) / 2.0) + fontsize * font.ascender

            for ch, adv in zip(text, advances):
                try:
                    tw.append(
                        fitz.Point(x, baseline),
                        ch,
                        font=font,
                        fontsize=fontsize,
                    )
                    inserted_chars += 1
                except Exception:
                    pass
                x += adv * advance_scale

    if inserted_chars:
        tw.write_text(page, render_mode=3, overlay=True)

    return inserted_chars


# -----------------------------
# OCR pipeline
# -----------------------------


def get_resource_dir() -> Path:
    """
    返回程序运行时的资源目录。

    开发环境：
        DeepSeekOCR_v2

    PyInstaller onedir：
        DeepSeekOCR\\_internal
    """
    if getattr(sys, "frozen", False):
        return Path(sys._MEIPASS)

    return Path(__file__).resolve().parent.parent


# 官方 paddlepaddle-gpu 3.3.1 @ cu129 wheel 实测内置的 cubin 架构集合，
# 对应 20/30/40/50 系消费级显卡（sm_75/80/86/89/120）。
SUPPORTED_CC = {"7.5", "8.0", "8.6", "8.9", "12.0"}


def gpu_info() -> tuple[str, str]:
    """返回 (compute_capability, GPU 名称)；无可用 GPU 时抛异常。"""
    import paddle

    if not paddle.is_compiled_with_cuda():
        raise RuntimeError("当前 PaddlePaddle 不是 GPU 版本，无法使用 NVIDIA GPU。")
    if paddle.device.cuda.device_count() <= 0:
        raise RuntimeError("当前系统没有可用的 NVIDIA CUDA GPU。")

    cap = paddle.device.cuda.get_device_capability(0)
    cc = f"{cap[0]}.{cap[1]}"

    name = "NVIDIA GPU"
    try:
        name = paddle.device.cuda.get_device_name(0)
    except Exception:
        pass

    return cc, name


def resolve_device(requested_device: str) -> str:
    """
    将用户请求的设备解析为实际运行设备。

    auto:
        有可用 CUDA GPU，且 compute capability 在受支持集合内，且通过
        paddle.utils.run_check() 实际试跑 -> gpu:0；否则回退 cpu。
        （显式校验架构，避免"装错 wheel"时在用户面前崩溃，见兼容矩阵报告。）

    cpu:
        强制 CPU

    gpu / gpu:0:
        强制使用 NVIDIA GPU。如果当前 Paddle 不是 CUDA 版本，或者没有可用 GPU，
        直接报错，不偷偷退回 CPU。
    """
    requested = requested_device.strip().lower()

    if requested == "auto":
        try:
            cc, _ = gpu_info()
            if cc in SUPPORTED_CC:
                import paddle

                paddle.utils.run_check()
                return "gpu:0"
        except Exception:
            pass

        return "cpu"

    if requested == "cpu":
        return "cpu"

    if requested in {"gpu", "gpu:0"}:
        gpu_info()
        import paddle

        paddle.utils.run_check()
        return "gpu:0"

    raise ValueError(
        f"未知计算设备：{requested_device}。"
        "可用选项：auto、cpu、gpu:0"
    )


def init_paddle(
    model_kind: str,
    device: str,
    models_dir_override: Path | None = None,
):
    from paddleocr import PaddleOCR

    actual_device = resolve_device(device)

    if model_kind == "mobile":
        det_name = "PP-OCRv5_mobile_det"
        rec_name = "PP-OCRv5_mobile_rec"
    else:
        det_name = "PP-OCRv5_server_det"
        rec_name = "PP-OCRv5_server_rec"

    print(f"OCR 模型：{det_name} + {rec_name}")
    print(f"请求计算设备：{device}")
    print(f"实际计算设备：{actual_device}")

    # 模型目录优先级：--models-dir 显式指定 > 引擎自带的 _internal/models > 开发目录 models。
    bundle_base = Path(__file__).resolve().parent.parent
    if models_dir_override is not None:
        models_base = models_dir_override
    else:
        models_base = bundle_base / "models"

    det_model_dir = models_base / det_name
    rec_model_dir = models_base / rec_name

    kwargs = dict(
        text_detection_model_name=det_name,
        text_recognition_model_name=rec_name,
        use_doc_orientation_classify=False,
        use_doc_unwarping=False,
        use_textline_orientation=False,
        device=actual_device,
    )

    if det_model_dir.is_dir() and rec_model_dir.is_dir():
        kwargs["text_detection_model_dir"] = str(det_model_dir)
        kwargs["text_recognition_model_dir"] = str(rec_model_dir)
        print(f"检测模型目录：{det_model_dir}")
        print(f"识别模型目录：{rec_model_dir}")
    else:
        print(
            f"警告：未找到本地模型目录 {models_base}，"
            "将尝试由 PaddleOCR 自动下载模型（需要联网）。",
            file=sys.stderr,
        )

    try:
        return PaddleOCR(**kwargs)

    except TypeError:
        # 仅允许 CPU 模式进行旧版兼容回退。GPU 模式绝不能悄悄退回 CPU。
        if actual_device != "cpu":
            raise

        kwargs.pop("device", None)

        try:
            return PaddleOCR(**kwargs)
        except TypeError:
            return PaddleOCR(
                use_doc_orientation_classify=False,
                use_doc_unwarping=False,
                use_textline_orientation=False,
            )


def render_page(page: fitz.Page, dpi: int):
    pix = page.get_pixmap(dpi=dpi, alpha=False)
    import numpy as np

    img = np.frombuffer(pix.samples, dtype=np.uint8)
    if pix.n >= 3:
        img = img.reshape(pix.height, pix.width, pix.n)[:, :, :3]
    else:
        img = img.reshape(pix.height, pix.width, pix.n)
        img = np.repeat(img, 3, axis=2)

    x_scale = page.rect.width / pix.width
    y_scale = page.rect.height / pix.height
    return img, x_scale, y_scale


def run_ocr(ocr: Any, img: Any) -> list[OCRLine]:
    results = ocr.predict(img)
    all_lines: list[OCRLine] = []
    for res in results:
        all_lines.extend(extract_ocr_lines(res))
    return all_lines


# -----------------------------
# CLI helpers
# -----------------------------


def build_deepseek_candidates(
    pages: dict[int, list[OCRLine]],
    mode: str,
    threshold: float,
) -> list[list[dict[str, Any]]]:
    pages_selected: list[list[dict[str, Any]]] = []

    for page_no, lines in pages.items():
        candidates = [i for i, line in enumerate(lines) if mode == "all" or line.score < threshold]
        if not candidates:
            continue

        if mode == "all":
            selected = list(range(len(lines)))
        else:
            selected_set: set[int] = set()
            for idx in candidates:
                for j in (idx - 1, idx, idx + 1):
                    if 0 <= j < len(lines):
                        selected_set.add(j)
            selected = sorted(selected_set)

        payload_lines = []
        candidate_set = set(candidates)
        for idx in selected:
            line = lines[idx]
            payload_lines.append({
                "page": page_no,
                "line": line.line_id,
                "score": round(line.score, 4),
                "candidate": idx in candidate_set,
                "text": line.text,
            })
        pages_selected.append(payload_lines)

    batches: list[list[dict[str, Any]]] = []
    for i in range(0, len(pages_selected), 10):
        batch: list[dict[str, Any]] = []
        for page_lines in pages_selected[i:i + 10]:
            batch.extend(page_lines)
        if batch:
            batches.append(batch)
    return batches


def submit_deepseek_batches(
    batches: list[list[dict[str, Any]]],
    api_key: str,
    workers: int,
    timeout: int,
) -> list[tuple[list[dict[str, Any]], dict[str, Any], int]]:
    if not batches:
        return []

    results: list[tuple[list[dict[str, Any]], dict[str, Any], int]] = []

    def worker(idx: int, batch: list[dict[str, Any]]):
        edits, usage = deepseek_batch_request(batch, api_key, timeout=timeout)
        return edits, usage, idx

    max_workers = max(1, min(workers, len(batches)))
    with ThreadPoolExecutor(max_workers=max_workers) as ex:
        futs = [ex.submit(worker, i, b) for i, b in enumerate(batches)]
        for fut in as_completed(futs):
            try:
                results.append(fut.result())
            except Exception as e:
                idx = -1
                try:
                    idx = next(i for i, f in enumerate(futs) if f is fut)
                except Exception:
                    pass
                print(f"  DeepSeek 批次失败：{e}", file=sys.stderr)
                results.append(([], {"error": str(e)}, idx))

    results.sort(key=lambda x: x[2])
    return results


# -----------------------------
# Output writing (quality-aware)
# -----------------------------


def _page_source_dpi(page: fitz.Page) -> float | None:
    """估算页面栅格内容的最高有效 DPI；页面无图片时返回 None。"""
    best = 0.0
    for item in page.get_images(full=True):
        xref = item[0]
        w = item[2] if len(item) > 2 else 0
        if w <= 0:
            continue
        rects = page.get_image_rects(xref)
        drawn_w = max((r.width for r in rects), default=0.0)
        if drawn_w > 0:
            dpi = w * 72.0 / drawn_w
            if dpi > best:
                best = dpi
    return best if best > 0 else None


def _render_page_jpeg(
    page: fitz.Page,
    dpi: int,
    quality: int,
    grayscale: bool,
) -> bytes:
    """把页面渲染为 JPEG 字节流（可选灰度）。"""
    cs = fitz.csGRAY if grayscale else fitz.csRGB
    pix = page.get_pixmap(dpi=dpi, alpha=False, colorspace=cs)
    return pix.tobytes("jpeg", jpg_quality=quality)


def _write_in_place(
    doc: fitz.Document,
    output_path: Path,
    start: int,
    end: int,
    pages_paragraphs: dict[int, list[list[OCRLine]]],
    ocr_dpi: int,
) -> int:
    """原图质量档位：在原文档上就地写入隐形文字层，保留原图与矢量内容。"""
    inserted = 0
    x_scale = 72.0 / ocr_dpi
    y_scale = 72.0 / ocr_dpi

    for page_no in range(start, end + 1):
        page = doc[page_no - 1]
        page_paras = pages_paragraphs.get(page_no, [])
        if page_paras:
            inserted += add_searchable_text_stream(
                doc, page, page_paras, x_scale=x_scale, y_scale=y_scale
            )

    doc.save(str(output_path), garbage=3, deflate=True, clean=False)
    return inserted


def _write_compressed(
    doc: fitz.Document,
    output_path: Path,
    start: int,
    end: int,
    pages_paragraphs: dict[int, list[list[OCRLine]]],
    ocr_dpi: int,
    profile: QualityProfile,
) -> tuple[int, int]:
    """
    压缩档位：处理范围内含图片的页面，按 min(源 DPI, profile.image_dpi) 重渲染为
    JPEG 背景图（可选灰度）再叠加隐形文字层；无图片的页面原样拷贝并在其上加文字层。
    绝不放大低分辨率原图，天然兼容透明/软遮罩图片。
    """
    assert profile.image_dpi is not None
    out = fitz.open()

    try:
        out.set_metadata(doc.metadata)
    except Exception:
        pass
    try:
        toc = doc.get_toc()
        if toc:
            out.set_toc(toc)
    except Exception:
        pass

    x_scale = 72.0 / ocr_dpi
    y_scale = 72.0 / ocr_dpi
    inserted = 0
    compressed = 0

    for i in range(len(doc)):
        src = doc[i]
        page_no = i + 1
        page_paras = pages_paragraphs.get(page_no, [])
        in_range = start <= page_no <= end

        source_dpi = _page_source_dpi(src) if in_range else None
        if in_range and source_dpi is not None:
            # 图片页：重渲染压缩
            render_dpi = int(round(min(source_dpi, profile.image_dpi)))
            new_page = out.new_page(width=src.rect.width, height=src.rect.height)
            img_bytes = _render_page_jpeg(
                src, render_dpi, profile.jpeg_quality, profile.grayscale
            )
            new_page.insert_image(new_page.rect, stream=img_bytes)
            compressed += 1
            if page_paras:
                inserted += add_searchable_text_stream(
                    out, new_page, page_paras, x_scale=x_scale, y_scale=y_scale
                )
        else:
            # 无图片页或范围外：原样拷贝；范围内的无图片页追加文字层
            out.insert_pdf(doc, from_page=i, to_page=i)
            if in_range and page_paras:
                new_page = out[out.page_count - 1]
                inserted += add_searchable_text_stream(
                    out, new_page, page_paras, x_scale=x_scale, y_scale=y_scale
                )

    out.save(str(output_path), garbage=3, deflate=True, clean=False)
    out.close()
    return inserted, compressed


def write_output(
    doc: fitz.Document,
    output_path: Path,
    start: int,
    end: int,
    pages_paragraphs: dict[int, list[list[OCRLine]]],
    ocr_dpi: int,
    profile: QualityProfile,
) -> tuple[int, int]:
    """按质量档位写入输出 PDF，返回 (写入文字层字符数, 压缩页数)。"""
    if profile.key == "original":
        return _write_in_place(doc, output_path, start, end, pages_paragraphs, ocr_dpi), 0
    return _write_compressed(doc, output_path, start, end, pages_paragraphs, ocr_dpi, profile)


def _verify_text_layer(output_path: Path, start: int, end: int) -> tuple[int, int]:
    """重新打开输出 PDF，统计可提取字符数与含文字页数。"""
    check_doc = fitz.open(str(output_path))
    check_chars = 0
    check_pages = 0
    try:
        for i in range(start - 1, end):
            if 0 <= i < len(check_doc):
                n = len(check_doc[i].get_text("text"))
                check_chars += n
                if n:
                    check_pages += 1
    finally:
        check_doc.close()
    return check_chars, check_pages


# -----------------------------
# Main
# -----------------------------


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="PaddleOCR + optional DeepSeek + PyMuPDF searchable PDF OCR v2.0.2"
    )
    parser.add_argument("input_pdf", nargs="?", help="输入 PDF")
    parser.add_argument("output_pdf", nargs="?", help="输出 PDF")

    parser.add_argument("--start", type=int, default=1, help="起始页（1-based）")
    parser.add_argument("--end", type=int, default=None, help="结束页（1-based，含）")
    parser.add_argument("--dpi", type=int, default=240, help="OCR 渲染 DPI")
    parser.add_argument("--ocr", choices=["server", "mobile"], default="server")
    parser.add_argument(
        "--device",
        choices=["auto", "cpu", "gpu:0"],
        default="auto",
        help="计算设备：auto=自动选择；cpu=CPU；gpu:0=NVIDIA GPU",
    )
    parser.add_argument(
        "--check-device",
        action="store_true",
        help="仅检查指定计算设备是否可用，不执行 OCR",
    )
    parser.add_argument(
        "--quality",
        choices=list(PROFILES.keys()),
        default="original",
        help="输出 PDF 质量/体积档位（original/high/balanced/compact）",
    )
    parser.add_argument(
        "--models-dir",
        default=None,
        help="PaddleOCR 模型根目录（默认使用程序自带目录）",
    )
    parser.add_argument(
        "--deepseek",
        choices=["off", "lowconf", "all"],
        default="lowconf",
        help="off=关闭；lowconf=仅低置信度行；all=所有 OCR 行",
    )
    parser.add_argument(
        "--deepseek-threshold",
        type=float,
        default=0.93,
        help="lowconf 模式下的置信度阈值，默认 0.93",
    )
    parser.add_argument(
        "--deepseek-workers",
        type=int,
        default=3,
        help="并行 DeepSeek 批次数，默认 3",
    )
    parser.add_argument(
        "--deepseek-timeout",
        type=int,
        default=120,
        help="单个 DeepSeek 请求超时秒数",
    )
    parser.add_argument(
        "--api-key",
        default=None,
        help="DeepSeek API key；不填则读取 DEEPSEEK_API_KEY 环境变量",
    )
    parser.add_argument("--json-out", default=None, help="OCR JSON 输出路径；默认 <output>.ocr.json")
    parser.add_argument("--txt-out", default=None, help="逻辑段落 TXT 输出路径；默认 <output>.txt")
    parser.add_argument(
        "--remove-ocr",
        dest="remove_ocr",
        action="store_true",
        default=True,
        help="处理前清理已有 OCR / PDF 文字层（默认开启）",
    )
    parser.add_argument(
        "--no-remove-ocr",
        dest="remove_ocr",
        action="store_false",
        help="保留输入 PDF 原有文字层",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    quality = get_profile(args.quality)

    # 设备探测模式：不需要输入 PDF。
    if args.check_device:
        try:
            actual_device = resolve_device(args.device)
            print(f"请求计算设备：{args.device}")
            print(f"实际计算设备：{actual_device}")
            if actual_device == "gpu:0":
                cc, name = gpu_info()
                print(f"GPU 名称：{name}")
                print(f"Compute Capability：{cc}")
            print("计算设备可用。")
            return 0
        except Exception as exc:
            print(f"计算设备不可用：{exc}", file=sys.stderr)
            return 1

    if not args.input_pdf or not args.output_pdf:
        print("缺少输入 PDF 或输出 PDF。", file=sys.stderr)
        return 2

    input_path = Path(args.input_pdf)
    output_path = Path(args.output_pdf)
    json_path = Path(args.json_out) if args.json_out else output_path.with_suffix(".ocr.json")
    txt_path = Path(args.txt_out) if args.txt_out else output_path.with_suffix(".txt")

    if not input_path.exists():
        print(f"输入文件不存在：{input_path}", file=sys.stderr)
        return 2

    if args.start < 1:
        print("--start 必须 >= 1", file=sys.stderr)
        return 2

    if args.end is not None and args.end < args.start:
        print("--end 必须 >= --start", file=sys.stderr)
        return 2

    print("=" * 54)
    print(" DeepSeek + PaddleOCR + PyMuPDF")
    print(" Searchable PDF OCR v2.0.2")
    print("=" * 54)
    print(f"输入：{input_path}")
    print(f"输出：{output_path}")
    print(f"DPI：{args.dpi}")
    print(f"OCR：{args.ocr}")
    print(f"DeepSeek：{args.deepseek}")
    print(f"输出质量档位：{quality.label}")
    print(f"清除已有 OCR：{'是' if args.remove_ocr else '否'}")

    if args.deepseek != "off":
        print(f"DeepSeek 模型：{DEEPSEEK_MODEL}（thinking disabled）")
        print(f"低置信度阈值：{args.deepseek_threshold}")

    if args.deepseek != "off":
        api_key = args.api_key or os.environ.get("DEEPSEEK_API_KEY")
        if not api_key:
            print("未找到 DeepSeek API key。请设置 DEEPSEEK_API_KEY，或使用 --api-key。", file=sys.stderr)
            return 2
    else:
        api_key = ""

    models_dir = Path(args.models_dir) if args.models_dir else None

    print("\n正在初始化 PaddleOCR……")
    t0 = time.perf_counter()
    ocr = init_paddle(args.ocr, args.device, models_dir_override=models_dir)
    print(f"PaddleOCR 初始化完成。({time.perf_counter() - t0:.1f}s)")

    doc = fitz.open(str(input_path))
    total_pages = len(doc)
    end_page = args.end if args.end is not None else total_pages
    end_page = min(end_page, total_pages)

    if args.start > total_pages:
        doc.close()
        print(f"起始页 {args.start} 超出 PDF 总页数 {total_pages}。", file=sys.stderr)
        return 2

    print(f"\nPDF 共 {total_pages} 页")
    print(f"本次处理：第 {args.start} - {end_page} 页")

    pages_lines: dict[int, list[OCRLine]] = {}
    pages_paragraphs: dict[int, list[list[OCRLine]]] = {}
    page_meta: list[dict[str, Any]] = []

    total_ocr_chars = 0
    total_ocr_lines = 0
    cleaned_pages = 0
    removed_invisible_blocks = 0
    removed_all_text_blocks = 0
    remaining_existing_text_pages = 0

    for page_no in range(args.start, end_page + 1):
        page = doc[page_no - 1]
        print("\n" + "=" * 54)
        print(f"第 {page_no}/{total_pages} 页")
        print("=" * 54)

        cleanup_stats = {
            "existing_text_chars": 0,
            "has_images": bool(page.get_images(full=True)),
            "removed_invisible_blocks": 0,
            "removed_all_text_blocks": 0,
            "remaining_text_chars": 0,
        }

        if args.remove_ocr:
            cleanup_stats = strip_existing_ocr_text(page)
            if cleanup_stats["existing_text_chars"]:
                print(
                    "已有文字层："
                    f"{cleanup_stats['existing_text_chars']} 字；"
                    f"移除不可见文字块：{cleanup_stats['removed_invisible_blocks']} 个；"
                    f"后续移除文字块：{cleanup_stats['removed_all_text_blocks']} 个。"
                )
                if cleanup_stats["removed_invisible_blocks"] or cleanup_stats["removed_all_text_blocks"]:
                    cleaned_pages += 1
                    removed_invisible_blocks += int(cleanup_stats["removed_invisible_blocks"])
                    removed_all_text_blocks += int(cleanup_stats["removed_all_text_blocks"])
                if cleanup_stats["remaining_text_chars"]:
                    remaining_existing_text_pages += 1
                    print(
                        "警告：清理后该页仍存在可提取文字，"
                        "其来源可能不是标准 OCR 内容流，已保留。"
                    )

        start = time.perf_counter()
        img, x_scale, y_scale = render_page(page, args.dpi)
        lines = run_ocr(ocr, img)

        if _detect_vertical_layout(lines):
            print("检测到竖排排版，已切换竖排列序（从右到左、列内从上到下）。")

        converted = []
        for line in lines:
            x0, y0, x1, y1 = line.bbox_px
            line.bbox_pt = (
                x0 * x_scale,
                y0 * y_scale,
                x1 * x_scale,
                y1 * y_scale,
            )
            converted.append(line)

        paragraphs = reconstruct_paragraphs(lines)
        pages_lines[page_no] = lines
        pages_paragraphs[page_no] = paragraphs

        chars = sum(len(r.text) for r in lines)
        lowconf = sum(1 for r in lines if r.score < args.deepseek_threshold)
        total_ocr_chars += chars
        total_ocr_lines += len(lines)

        print(f"PaddleOCR：{len(lines)} 行 / {chars} 字；低置信度：{lowconf} 行")
        print(f"逻辑段落：{len(paragraphs)}")
        print(f"本页 OCR 耗时：{time.perf_counter() - start:.1f} 秒")

        page_meta.append({
            "page": page_no,
            "ocr_lines": len(lines),
            "ocr_chars": chars,
            "lowconf_lines": lowconf,
            "paragraphs": len(paragraphs),
            "existing_text_chars": cleanup_stats["existing_text_chars"],
            "has_images": cleanup_stats["has_images"],
            "removed_invisible_ocr_blocks": cleanup_stats["removed_invisible_blocks"],
            "removed_all_text_blocks": cleanup_stats["removed_all_text_blocks"],
            "remaining_existing_text_chars": cleanup_stats["remaining_text_chars"],
        })

    total_usage = {
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "total_tokens": 0,
        "reasoning_tokens": 0,
    }
    deepseek_applied = 0
    deepseek_batches = 0
    deepseek_errors = 0

    if args.deepseek != "off":
        print("\n================================================")
        print("DeepSeek 批量复核")
        print("================================================")

        batches = build_deepseek_candidates(
            pages_lines,
            mode=args.deepseek,
            threshold=args.deepseek_threshold,
        )
        deepseek_batches = len(batches)
        print(f"需要调用 DeepSeek 的批次：{len(batches)}")

        line_objects = {
            (page_no, line.line_id): line
            for page_no, lines in pages_lines.items()
            for line in lines
        }

        results = submit_deepseek_batches(
            batches,
            api_key=api_key,
            workers=args.deepseek_workers,
            timeout=args.deepseek_timeout,
        )

        for edits, usage, idx in results:
            if usage.get("error"):
                deepseek_errors += 1
                continue

            for key in total_usage:
                total_usage[key] += int(usage.get(key, 0) or 0)

            applied = validate_and_apply_edits({}, edits, line_objects)
            deepseek_applied += applied

        for page_no, lines in pages_lines.items():
            pages_paragraphs[page_no] = reconstruct_paragraphs(lines)

        print(f"DeepSeek 批次：{deepseek_batches}")
        print(f"DeepSeek 修改字符：{deepseek_applied}")
        print(f"DeepSeek 错误批次：{deepseek_errors}")
        print(
            "DeepSeek tokens："
            f" input={total_usage['prompt_tokens']}, "
            f" output={total_usage['completion_tokens']}, "
            f" total={total_usage['total_tokens']}"
        )

    def dump_ocr_results(
        txt_target: Path,
        json_target: Path,
        inserted_chars: int,
        compressed_images: int,
    ) -> None:
        txt_parts: list[str] = []
        for page_no in range(args.start, end_page + 1):
            paras = pages_paragraphs.get(page_no, [])
            paragraph_texts = []
            for para in paras:
                t = ""
                for line in para:
                    t = join_visual_lines(t, line.text)
                if t:
                    paragraph_texts.append(t)
            txt_parts.append("\n\n".join(paragraph_texts))

        txt_target.write_text("\f".join(txt_parts), encoding="utf-8")

        json_data = {
            "version": "2.0.2",
            "input": str(input_path),
            "output": str(output_path),
            "dpi": args.dpi,
            "ocr_model": args.ocr,
            "device": args.device,
            "quality": quality.key,
            "quality_label": quality.label,
            "deepseek_mode": args.deepseek,
            "deepseek_model": DEEPSEEK_MODEL if args.deepseek != "off" else None,
            "deepseek_thinking": "disabled" if args.deepseek != "off" else None,
            "deepseek_threshold": args.deepseek_threshold,
            "remove_existing_ocr": args.remove_ocr,
            "stats": {
                "total_pages": total_pages,
                "processed_pages": end_page - args.start + 1,
                "ocr_lines": total_ocr_lines,
                "ocr_chars": total_ocr_chars,
                "inserted_chars": inserted_chars,
                "compressed_pages": compressed_images,
                "cleaned_pages": cleaned_pages,
                "removed_invisible_ocr_blocks": removed_invisible_blocks,
                "removed_all_text_blocks": removed_all_text_blocks,
                "pages_with_remaining_existing_text": remaining_existing_text_pages,
                "deepseek_batches": deepseek_batches,
                "deepseek_modified_chars": deepseek_applied,
                "deepseek_usage": total_usage,
                "deepseek_errors": deepseek_errors,
            },
            "pages": [
                {
                    "page": p,
                    "lines": [asdict(line) for line in pages_lines[p]],
                    "paragraph_count": len(pages_paragraphs[p]),
                }
                for p in sorted(pages_lines)
            ],
            "page_meta": page_meta,
        }

        json_target.write_text(
            json.dumps(json_data, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    print("\n================================================")
    print(f"正在写入 PDF 文字层（质量档位：{quality.label}）……")
    print("================================================")

    save_start = time.perf_counter()
    try:
        inserted_chars_total, compressed_images = write_output(
            doc,
            output_path,
            args.start,
            end_page,
            pages_paragraphs,
            args.dpi,
            quality,
        )
    except Exception as exc:
        doc.close()
        print(f"错误：PDF 保存失败：{exc}", file=sys.stderr)
        failed_suffix = ".failed.ocr.json"
        failed_stem = output_path.stem[
            : max(1, 255 - len(str(output_path.parent)) - 1 - len(failed_suffix))
        ]
        failed_txt = output_path.with_name(failed_stem + ".failed.txt")
        failed_json = output_path.with_name(failed_stem + failed_suffix)
        try:
            dump_ocr_results(failed_txt, failed_json, 0, 0)
        except Exception as dump_exc:
            print(f"另外保存 OCR 结果也失败：{dump_exc}", file=sys.stderr)
            return 4
        print("已识别的文字与坐标已另存，识别成果没有丢失：", file=sys.stderr)
        print(f"  TXT ：{failed_txt}", file=sys.stderr)
        print(f"  JSON：{failed_json}", file=sys.stderr)
        return 4
    doc.close()
    save_elapsed = time.perf_counter() - save_start
    print(f"PDF 保存完成：{save_elapsed:.1f}s")
    if compressed_images:
        print(f"压缩页面：{compressed_images} 页")

    try:
        check_chars, check_pages = _verify_text_layer(output_path, args.start, end_page)
        print(f"文字层验证：{check_chars} 个可提取字符 / {check_pages} 页")
        if check_chars == 0 and total_ocr_chars > 0:
            print("错误：PDF 已保存，但没有可提取文字层。请检查程序。", file=sys.stderr)
            return 3
    except Exception as exc:
        print(f"文字层验证失败：{exc}", file=sys.stderr)

    dump_ocr_results(txt_path, json_path, inserted_chars_total, compressed_images)

    print("\n================================================")
    print("OCR 完成")
    print("================================================")
    print(f"输出文件：{output_path}")
    print(f"OCR TXT：{txt_path}")
    print(f"OCR JSON：{json_path}")
    print(f"OCR 行数：{total_ocr_lines}")
    print(f"OCR 字符：{total_ocr_chars}")
    print(f"写入文字层字符：{inserted_chars_total}")
    if args.remove_ocr:
        print(f"清理旧文字层页面：{cleaned_pages}")
        print(f"移除不可见 OCR 文字块：{removed_invisible_blocks}")
        print(f"移除剩余文字块：{removed_all_text_blocks}")
        if remaining_existing_text_pages:
            print(f"清理后仍有原文字层的页面：{remaining_existing_text_pages}")
    if args.deepseek != "off":
        print(f"DeepSeek 修改字符：{deepseek_applied}")
        print(f"DeepSeek 总 tokens：{total_usage['total_tokens']}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
