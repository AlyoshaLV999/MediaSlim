"""Configuration for duplicate image scanning and deletion."""

from __future__ import annotations

import math
import os
from dataclasses import asdict, dataclass


@dataclass(slots=True)
class DedupeSettings:
    """Parameters governing image fingerprinting, candidate retrieval, and deletion."""

    include_subfolders: bool = True
    fingerprint_workers: int = 8
    compare_workers: int = 12

    candidate_phash_distance: int = 14
    candidate_hist_corr_min: float = 0.82
    aspect_ratio_rel_tol: float = 0.02

    verify_max_side: int = 1600
    final_ssim_min: float = 0.9960
    final_mae_max: float = 2.6
    edge_mismatch_max: float = 0.020
    edge_tolerance_px: float = 1.5
    local_diff_pixel_threshold: int = 14
    local_window: int = 28
    local_change_frac_max: float = 0.055

    move_to_recycle_bin: bool = True

    @classmethod
    def default_for_machine(cls) -> DedupeSettings:
        """Choose conservative worker counts based on host CPU count."""
        cpu = os.cpu_count() or 8
        compare = min(12, max(4, cpu - 4))
        fp = min(8, max(2, cpu // 3))
        return cls(fingerprint_workers=fp, compare_workers=compare)

    def to_dict(self) -> dict[str, object]:
        """Serialize settings into a JSON-compatible dictionary."""
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: object) -> DedupeSettings:
        """Build validated settings from a mapping; invalid fields raise ValueError."""
        defaults = cls.default_for_machine()
        if raw is None:
            return defaults
        if not isinstance(raw, dict):
            raise TypeError("图像去重配置应为 JSON 对象")
        for name, expected in asdict(defaults).items():
            value = raw.get(name, expected)
            expected_type = type(expected)
            if expected_type is float and type(value) is int:
                value = float(value)
            if type(value) is not expected_type or (
                type(value) is float and not math.isfinite(value)
            ):
                raise ValueError(f"图像去重配置项 {name} 的值无效")
            setattr(defaults, name, value)
        return defaults


Settings = DedupeSettings
