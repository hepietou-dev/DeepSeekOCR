# -*- coding: utf-8 -*-
"""
输出 PDF 质量/体积控制。

提供若干"预设档位"（QualityProfile），每个档位决定：
  - image_dpi   : 嵌入图片的 DPI 上限（超过该 DPI 的图片会被等比缩小；None 表示不改动图片）
  - jpeg_quality: 嵌入图片 JPEG 质量（1-100）
  - grayscale   : 是否转为灰度（当前所有档位均为彩色，保留此字段供后续扩展）

"original" 档位保留输入 PDF 的原始页面图像，只在其上叠加隐形文字层，
体积最大、画质无损；其余档位会就地压缩处理页内的嵌入图片
（封顶 DPI + JPEG 质量，绝不放大低分辨率原图），体积更小，
代价是图片有轻微有损压缩（扫描件场景下通常不可感知）。

这个模块刻意保持"纯数据 + 纯函数"，不依赖 PaddleOCR / PyMuPDF 之外的重型库，
便于单元测试与独立复用。
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class QualityProfile:
    key: str
    label: str
    description: str
    image_dpi: int | None
    jpeg_quality: int
    grayscale: bool = False


# 预设档位（key 是 CLI / GUI 传递的稳定标识）。
PROFILES: dict[str, QualityProfile] = {
    "original": QualityProfile(
        key="original",
        label="原图质量（体积最大）",
        description="保留输入 PDF 的原始页面图像，仅叠加隐形文字层；体积最大、画质无损。",
        image_dpi=None,
        jpeg_quality=100,
    ),
    "high": QualityProfile(
        key="high",
        label="高质量",
        description="图片封顶 300 DPI、JPEG 质量 90；体积较大、画质接近原图。",
        image_dpi=300,
        jpeg_quality=90,
    ),
    "balanced": QualityProfile(
        key="balanced",
        label="均衡（推荐）",
        description="图片封顶 200 DPI、JPEG 质量 78；体积与画质较为平衡。",
        image_dpi=200,
        jpeg_quality=78,
    ),
    "compact": QualityProfile(
        key="compact",
        label="高压缩（体积最小）",
        description="图片封顶 150 DPI、转灰度、JPEG 质量 55；体积最小，适合存档/分享。",
        image_dpi=150,
        jpeg_quality=55,
        grayscale=True,
    ),
}

DEFAULT_PROFILE_KEY = "original"


def get_profile(key: str) -> QualityProfile:
    """按 key 取档位；未知 key 回退到默认档位。"""
    return PROFILES.get(key, PROFILES[DEFAULT_PROFILE_KEY])


def profile_keys() -> list[str]:
    """返回所有档位 key（保持定义顺序）。"""
    return list(PROFILES.keys())
