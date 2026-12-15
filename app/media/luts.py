"""LUT → ffmpeg 滤镜串。觅影里 LUT 是手动选的（决策引擎已随 phase0 移除）。"""
from __future__ import annotations
from pathlib import Path


def ffmpeg_lut_filter(lut_path: Path | None, mode: str) -> str | None:
    """生成 ffmpeg -vf 用的 LUT 滤镜串。
    cube  → lut3d='路径'
    none  → None
    """
    if mode == "cube" and lut_path:
        p = str(lut_path).replace("\\", "/").replace(":", r"\:").replace("'", r"\'")
        return f"lut3d='{p}'"
    return None
