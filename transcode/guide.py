"""Local, offline guide for desktop encoding choices and their tradeoffs."""

from .presets import METHOD_PRESETS


def guide_markdown() -> str:
    """Describe actual encoder mappings, controls and conditional size estimates."""
    methods = "\n".join(
        f"| {preset.label} | `{preset.encoder('h265')}` / `{preset.encoder('av1')}` "
        f"| {preset.speed} | {preset.h265_quality} / {preset.av1_quality} | {preset.description} |"
        for preset in METHOD_PRESETS.values()
    )
    return f"""# 本机编码与设置

设备信息：Intel Core i7-14700HX、32 GB 内存、NVIDIA GeForce RTX 4070 Laptop GPU（8 GB 显存）。
软件编码使用 CPU；NVENC 使用 NVIDIA 的专用硬件编码器。实际能否使用 GPU 还取决于本机驱动、FFmpeg 构建及运行环境；任务启动时检查编码器，失败时显示 FFmpeg 错误。编码与帧率设置并不启用 GPU 解码，解码仍由 FFmpeg 默认流程决定。

**当前默认**：H.265 为 `libx265`；AV1 为 `libsvtav1`，即 SVT-AV1 软件编码。切换到 GPU 方案才使用 `hevc_nvenc` 或 `av1_nvenc`。

## 编码方案（初始值，可手动修改）

| 方案 | H.265 / AV1 编码器 | 速度 | H.265 / AV1 质量值 | 取舍 |
|:--|:--|:--|:--|:--|
{methods}

软件编码的质量值叫 **CRF**，硬件编码的质量值叫 **CQ**。两者以及不同编码格式的数字不可横向等价比较。数字越小通常越清晰、输出越大；数值升高会先损失纹理、细节和暗部，再出现涂抹或色带。软件速度档位映射为 x265 原名或 SVT-AV1 数值（`medium`→8、`slow`→6）；NVENC 为 p1–p7（`fast`→p3、`medium`→p5、`slow`→p6），p7 较慢。速度档位主要影响编码时间与压缩效率，并非直接表示成片帧率。

**建议起点**：希望尽量省空间时用 CPU 均衡 AV1（CRF 30、原帧率、不限码率）；重视处理速度时用 GPU 均衡 AV1（CQ 28、原帧率、不限码率）。如果播放设备对 AV1 兼容性不足，选 H.265 的 CPU 均衡（CRF 26）或 GPU 均衡（CQ 25）。先用短片试转，检查运动、文字、暗部和音轨，再根据结果每次调整质量值 2–3。CPU 高压缩以较高 CRF 换取更小体积，纹理损失可能更明显；GPU 快速通常更快、压缩效率可能较低，具体结果需实测。

## 帧率、峰值码率与压缩率

| 设置 | 体积影响 | 画质 / 运动影响 |
|:--|:--|:--|
| 原帧率 | 保留原视频时序；体积由内容和质量值决定 | 避免降帧造成的运动不连贯 |
| 60 / 30 / 24 fps 上限 | 仅源帧率更高时生效；60→30 帧数减半，文件大小不一定减半 | 运动越快，降帧的可见损失越明显 |
| 不限峰值码率 | 质量优先，复杂画面可能增大文件 | 不因上限额外损失细节 |
| 2M / 4M / 6M | 限制视频峰值；上限越低通常越省空间 | 过低会让快速运动、噪点和细节模糊；高分辨率尤其明显 |

**压缩率没有固定值**：与原编码、分辨率、运动、噪声、原码率、音轨和所选质量值有关。界面只在输出比原文件小时归档替换；实际节省率按 `(原文件大小 − 输出文件大小) / 原文件大小` 计算。

举例说明码率的量级，而非效果承诺：如果原视频平均视频码率是 8 Mbps，输出平均码率最终恰好为 4 Mbps，单看视频部分约减少 50%；若最终为 2 Mbps，则约减少 75%。峰值码率是上限而非目标平均值，不能用 4M 按钮推断最终文件一定减少 50%；音频和字幕也占空间。如果检测到源平均视频码率已经不高于所设上限，程序会跳过该上限。

**场景预设**填入质量、速度、帧率和码率的起始值；随后可以逐项调整。场景中的软件 CRF 数字不会直接套用到 GPU CQ。新加入的任务保存当时的选项，修改界面不改变已经入队的任务。转码会复制音频和字幕，MP4 不支持的源轨道可能导致任务失败，请以任务错误信息定位。

**输出页**可修改临时输出目录并列出该目录的直接子文件（视频格式）。每条可单独删除，确认后永久移除；队列中的源文件及运行中任务的输出不可从此页删除。更换目录只影响之后加入队列的任务。

资料：[FFmpeg 编码器说明](https://ffmpeg.org/ffmpeg-codecs.html) · [NVIDIA FFmpeg 编码指南](https://docs.nvidia.com/video-technologies/video-codec-sdk/13.1/ffmpeg-with-nvidia-gpu/) · [NVIDIA NVENC 架构与性能](https://docs.nvidia.com/video-technologies/video-codec-sdk/13.1/nvenc-application-note/)。
"""
