"""Desktop encoding methods tuned as starting points for the supplied CPU and GPU."""

from dataclasses import dataclass


@dataclass(frozen=True)
class MethodPreset:
    """A method's encoder family, speed, and initial quality for each codec."""

    label: str
    hardware: bool
    speed: str
    h265_quality: int
    av1_quality: int
    description: str

    def quality(self, codec: str) -> int:
        """Return an initial CRF or CQ value for the chosen codec."""
        return self.av1_quality if codec == "av1" else self.h265_quality

    def encoder(self, codec: str) -> str:
        """Return the actual FFmpeg encoder name for this method and codec."""
        return ("av1_nvenc" if codec == "av1" else "hevc_nvenc") if self.hardware else (
            "libsvtav1" if codec == "av1" else "libx265"
        )


METHOD_PRESETS: dict[str, MethodPreset] = {
    "cpu-balanced": MethodPreset("CPU 均衡", False, "medium", 26, 30, "软件编码，体积与时间兼顾"),
    "cpu-compact": MethodPreset("CPU 高压缩", False, "slow", 27, 32, "更慢，通常更省空间，细节损失较多"),
    "gpu-balanced": MethodPreset("GPU 均衡", True, "medium", 25, 28, "NVENC 硬件编码，优先速度"),
    "gpu-compact": MethodPreset("GPU 高压缩", True, "slower", 27, 30, "NVENC p7 较慢档位，以时间换压缩效率；相同画质仍应与 CPU 方案实测比较"),
    "gpu-fast": MethodPreset("GPU 快速", True, "fast", 27, 30, "更快，通常需要更多空间"),
}
