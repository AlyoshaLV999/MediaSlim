"""Configuration for duplicate video scanning, matching, and safe cleanup."""

from __future__ import annotations

import math
import os
from dataclasses import asdict, dataclass


@dataclass(slots=True)
class VideoDedupeSettings:
    """Parameters governing multi-frame video fingerprinting and matching."""

    include_subfolders: bool = True
    fingerprint_workers: int = 4
    io_mode: str = "auto"
    prefetch_buffer_mb: int = 256
    disconnect_wait_seconds: int = 180

    duration_tol_seconds: float = 3.0
    duration_tol_ratio: float = 0.03
    aspect_ratio_rel_tol: float = 0.04

    frame_phash_max_dist: int = 12
    median_phash_max_dist: float = 8.0
    min_matched_frames: int = 4
    min_match_ratio: float = 0.65
    min_hist_corr: float = 0.72
    max_thumb_mae: float = 24.0
    min_thumb_ssim: float = 0.78

    move_to_recycle_bin: bool = True
    keep_mode: str = "highest"

    @property
    def keep_lowest(self) -> bool:
        """Return True when automatic cleanup retains the lowest-clarity copy."""
        return self.keep_mode == "lowest"

    @classmethod
    def default_for_machine(cls) -> VideoDedupeSettings:
        """Choose conservative worker counts based on host CPU cores."""
        cpu = os.cpu_count() or 8
        workers = min(8, max(2, cpu // 3))
        return cls(fingerprint_workers=workers)

    def to_dict(self) -> dict[str, object]:
        """Serialize settings into a JSON-compatible dictionary."""
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: object) -> VideoDedupeSettings:
        """Build validated settings from a mapping; invalid fields raise ValueError."""
        defaults = cls.default_for_machine()
        if raw is None:
            return defaults
        if not isinstance(raw, dict):
            raise TypeError("视频去重配置应为 JSON 对象")
        for name, expected in asdict(defaults).items():
            value = raw.get(name, expected)
            expected_type = type(expected)
            if expected_type is float and type(value) is int:
                value = float(value)
            if type(value) is not expected_type or (
                type(value) is float and not math.isfinite(value)
            ):
                raise ValueError(f"视频去重配置项 {name} 的值无效")
            setattr(defaults, name, value)
        if defaults.io_mode not in {"auto", "hdd", "ssd"}:
            raise ValueError("视频去重配置项 io_mode 的值无效")
        if defaults.keep_mode not in {"highest", "lowest"}:
            raise ValueError("视频去重配置项 keep_mode 的值无效")
        if not 1 <= defaults.fingerprint_workers <= 32:
            raise ValueError("视频去重配置项 fingerprint_workers 超出范围")
        if not 32 <= defaults.prefetch_buffer_mb <= 2048:
            raise ValueError("视频去重配置项 prefetch_buffer_mb 超出范围")
        if not 0 <= defaults.disconnect_wait_seconds <= 600:
            raise ValueError("视频去重配置项 disconnect_wait_seconds 超出范围")
        return defaults
