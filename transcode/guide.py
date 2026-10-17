"""Offline parameter guide generated from the same method presets as the UI."""

from .presets import METHOD_PRESETS


# User-provided Windows full-build inventory (README.txt); runtime checks still apply.
REFERENCE_FFMPEG_VERSION = "2026-10-04-git-a35c879992-full_build-www.gyan.dev"


def guide_markdown() -> str:
    """Describe each control's size and quality tradeoff with readable tables."""
    methods = "\n".join(
        f"| {preset.label} | `{preset.encoder('h265')}` / `{preset.encoder('av1')}` "
        f"| {preset.speed} | {preset.h265_quality} / {preset.av1_quality} "
        f"| {preset.description} |"
        for preset in METHOD_PRESETS.values()
    )
    return f"""# 参数指南

**先用 30–60 秒代表性片段试转**，对照文字、运动、暗部和实际文件大小。下面的方向是常见趋势，不保证具体节省比例。队列在导入时保存参数；改动界面只影响新任务。

## 本机参考与可用性

| 项目 | 信息 |
|:--|:--|
| 用户提供的 FFmpeg | `{REFERENCE_FFMPEG_VERSION}`（Windows 64 位 full build） |
| 已列出的视频编码器 | `libx265`、`libsvtav1`、`hevc_nvenc`、`av1_nvenc` |
| 已列出的音频编码器 | `libmp3lame`、`libopus`、`libvorbis`、`aac`、`flac`、`pcm_s16le` |

以上是**参考构建**，不是对正在运行的 FFmpeg 或 GPU 驱动的检测结果。程序执行前检查所选编码器；NVENC 还需显卡和驱动支持。参考硬件：Intel Core i7-14700HX、32 GB 内存、GeForce RTX 4070 Laptop GPU。

## 视频：先选编码与方案

| 控件 | 改动后的体积 / 压缩率 | 对画质和使用的影响 |
|:--|:--|:--|
| H.265 / HEVC | 同观感下通常比旧 H.264 更省空间；与 AV1 的结果依素材而变 | 解码兼容性一般优于 AV1；重编码仍可能损失细节 |
| AV1 | 同观感下通常有更高的压缩潜力；软件编码耗时可能明显增加 | 部分旧设备或播放器不支持；相同 CRF 数字不可与 H.265 横向比较 |

**方案初始值**（H.265 / AV1 分别对应一个质量值，可在入队前修改）：

| 方案 | H.265 / AV1 编码器 | 速度 | CRF 或 CQ | 体积与画质取舍 |
|:--|:--|:--|:--|:--|
{methods}

**GPU 也能做高压缩。**“GPU 高压缩”使用 NVENC 较慢的 `p7` 速度档、`hq` 调优和全分辨率多遍编码，允许硬件编码器花更多时间提高压缩效率；CQ 默认值偏向更小体积，会增加细节损失风险。它不保证比 `libx265` 或 `libsvtav1` 在**同等主观画质**下更小。要比方案，请分别试转同一段素材并对照画质与体积。`slower` 在 NVENC 映射为 `p7`；`medium` 为 `p5`，`fast` 为 `p3`。

## 视频：画质与压缩限制

| 参数 | 想要更小的文件 | 对画质 / 流畅度的代价 |
|:--|:--|:--|
| 质量 CRF（CPU，0–63） / CQ（NVENC，1–51） | **增大数值**通常更省空间；减小数值通常更清晰但更大 | 数值过高可出现涂抹、色带和文字模糊。不同编码器的数值不能直接比较；先以默认值为起点，每次调 2–3 并试转 |
| 编码速度 `fast` → `medium` → `slow` / `slower` | **更慢**通常提升同等画质下的压缩效率，可能得到更小文件 | 主要增加编码时间，不改变播放帧率；更快通常需要更高码率才有相似观感。SVT-AV1 使用 0–13 档映射，NVENC 使用 p1–p7 |
| 帧率上限：原帧率 / 24 / 30 / 60 / 自定义 | 当源帧率较高时，降低上限会减少编码帧数，通常缩小文件 | 快速运动可能不连贯；源帧率不高于目标时不会补帧；帧数减半不代表体积减半 |
| 峰值码率：不限 / 2M / 4M / 6M / 自定义 | 较低上限可能限制复杂片段的大小；“不限”由 CRF/CQ 分配码率 | 低上限可能在运动、噪点和 4K 中明显损失质量；这是**峰值**而非平均值。源码率已不高于上限时程序跳过该限制 |
| 内容场景 | 载入对应 CRF、速度、帧率和峰值上限，效果取决于各参数 | 预设只是起点，套用后可逐项改动；高压缩场景可能牺牲纹理或动作流畅性 |
| 跳过同编码 | 跳过转码，保留原文件大小 | 避免重复编码的画质损失；仅按目标编码判断，不检查帧率和码率需求 |

**实际节省率** = `(原文件大小 − 输出文件大小) / 原文件大小`。源片若已经高效压缩，再编码可能变大；音轨、分辨率、噪点和内容复杂度也会影响结果。4M 峰值不等于 4 Mbps 平均码率，更不保证文件减半。

## 音频：格式、采样和码率

| 参数 | 对体积 / 压缩率的影响 | 对听感的影响 |
|:--|:--|:--|
| 格式 MP3 / AAC / Opus / Ogg Vorbis | 均为有损格式；在相近码率下体积通常相近，编码效率因格式和素材而异 | 重复有损编码不能恢复源音质；Opus 可能在较低码率下保留较好听感，兼容性需自行确认 |
| FLAC / WAV | FLAC 无损压缩通常小于 WAV；源为有损文件时转换为无损格式常会增大文件 | 保留输入解码后的数据，但不能修复已有损伤；WAV 使用 16 位 PCM |
| 有损目标码率 64–320 kbps（按格式限制） | **降低码率**通常直接减小音频文件；较高码率通常更大 | 降低后高频、瞬态或复杂音乐更容易失真；无损格式不使用目标码率 |
| 采样频率：自动或指定值 | 降低频率有时略省空间，受编码器与目标码率影响 | 降低可能丢失高频；升频不能恢复细节。Opus 输出按 48 kHz 处理；Ogg Vorbis 在某些组合下会自动调整 |

## 输出、归档与队列

| 选项 | 行为与结果 |
|:--|:--|
| 统一输出目录 | 音频和视频都使用“输出”页的路径。导入时保存路径，之后修改只影响新任务；该页列出当前目录中的视频和音频文件 |
| 自动归档 | 视频校验成功后按实际大小处理；较小的输出可能移到源目录，因而不再显示在输出页；音频不自动归档 |
| 保留原文件 | 默认开启，保留视频源文件但增加磁盘占用；关闭后成功归档可能替换源文件。音频始终保留源文件 |
| 对比与删除 | 输出页仅为有对应源文件的视频提供对比；永久删除前会再次核对文件，运行中的任务和队列源文件受到保护 |

队列的源信息来自实际探测值；“建议”只针对单个选中视频和**当前界面参数**。其码率条件演算假设输出平均码率恰等于所选峰值，不能当作体积或画质保证。对比播放需要 QtMultimedia，AV1 播放能力取决于本机后端。

参考：[FFmpeg 编码器文档](https://ffmpeg.org/ffmpeg-codecs.html) · [NVIDIA FFmpeg 指南](https://docs.nvidia.com/video-technologies/video-codec-sdk/13.1/ffmpeg-with-nvidia-gpu/) · [Qt Multimedia](https://doc.qt.io/qt-6/qtmultimedia-index.html)。
"""
