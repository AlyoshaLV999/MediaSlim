"""Image preset snapshots shared by the UI and offline parameter guide."""
from dataclasses import dataclass


@dataclass(frozen=True)
class ImagePreset:
    """All user-adjustable encoding values and a qualitative tradeoff."""

    label: str
    format_key: str
    quality: int
    effort: int
    lossless: bool
    description: str


IMAGE_PRESETS = {
    "jxl_lossless": ImagePreset("JPEG XL 像素无损", "jxl", 100, 8, True,
                                "逐像素校验；通常较慢，文件大小取决于素材；旧软件兼容性较低"),
    "png_lossless": ImagePreset("PNG 无损", "png", 100, 9, True,
                                "逐像素校验；质量不损失，已有优化 PNG 可能变大"),
    "webp_lossless": ImagePreset("WebP 无损", "webp", 100, 6, True,
                                 "逐像素校验；有时比 PNG 更小，编码较慢"),
    "jxl_balanced": ImagePreset("JPEG XL 均衡", "jxl", 85, 7, False,
                                "有损；一般可明显减小文件，可能损失细微纹理"),
    "webp_balanced": ImagePreset("WebP 均衡", "webp", 82, 5, False,
                                 "有损；通常更小，复杂纹理和细字可能变软"),
    "jpeg_small": ImagePreset("JPEG 小体积", "jpeg", 72, 4, False,
                               "有损；广泛兼容，噪点和文字可能产生明显伪影；不支持透明"),
}
