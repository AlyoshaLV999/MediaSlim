"""Offline parameter guide generated from the same method presets as the UI."""

from mediaslim.audio.extract import EXTRACT_FORMATS
from mediaslim.config.presets import METHOD_PRESETS
from mediaslim.image.presets import IMAGE_PRESETS

REFERENCE_FFMPEG_VERSION = "2026-10-04-git-a35c879992-full_build-www.gyan.dev"


def guide_markdown() -> str:
    """Describe each control's size, quality, extraction, and dedupe tradeoffs."""
    methods = "\n".join(
        f"| {preset.label} | `{preset.encoder('h265')}` / `{preset.encoder('av1')}` "
        f"| {preset.speed} | {preset.h265_quality} / {preset.av1_quality} "
        f"| {preset.description} |"
        for preset in METHOD_PRESETS.values()
    )
    image_methods = "\n".join(
        f"| {preset.label} | {preset.format_key.upper()} | {preset.quality} | {preset.effort} | "
        f"{'是' if preset.lossless else '否'} | {preset.description} |"
        for preset in IMAGE_PRESETS.values()
    )
    extract_rows = "\n".join(
        f"| {fmt.label} | `{fmt.extension}` | {fmt.description} |"
        for fmt in EXTRACT_FORMATS.values()
    )
    return f"""**先用 30–60 秒代表性片段试转**，对照文字、运动、暗部和实际文件大小。下面的方向是常见趋势，不保证具体节省比例。视频、音频、音频提取和图像的待启动任务在实际开始时读取当前界面参数；正在运行或暂停的任务继续使用已启动的参数。

## 本机参考与可用性

| 项目 | 信息 |
|:--|:--|
| 用户提供的 FFmpeg | `{REFERENCE_FFMPEG_VERSION}`（Windows 64 位 full build） |
| 已列出的视频编码器 | `libx265`、`libsvtav1`、`hevc_nvenc`、`av1_nvenc` |
| 已列出的音频编码器 | `libmp3lame`、`libopus`、`libvorbis`、`aac`、`flac`、`pcm_s16le` |

## 视频转码：先选编码与方案

| 控件 | 改动后的体积 / 压缩率 | 对画质和使用的影响 |
|:--|:--|:--|
| H.265 / HEVC | 同观感下通常比旧 H.264 更省空间；与 AV1 的结果依素材而变 | 解码兼容性一般优于 AV1；重编码仍可能损失细节 |
| AV1 | 同观感下通常有更高的压缩潜力；软件编码耗时可能明显增加 | 部分旧设备或播放器不支持；相同 CRF 数字不可与 H.265 横向比较 |

| 方案 | H.265 / AV1 编码器 | 速度 | CRF 或 CQ | 体积与画质取舍 |
|:--|:--|:--|:--|:--|
{methods}

| 参数 | 想要更小的文件 | 对画质 / 流畅度的代价 |
|:--|:--|:--|
| 质量 CRF（CPU，0–63） / CQ（NVENC，1–51） | **增大数值**通常更省空间；减小数值通常更清晰但更大 | 数值过高可出现涂抹、色带和文字模糊 |
| 编码速度 `fast` → `medium` → `slow` / `slower` | **更慢**通常提升同等画质下的压缩效率 | 主要增加编码时间，不改变播放帧率 |
| 帧率上限：原帧率 / 24 / 30 / 60 / 自定义 | 源帧率较高时降低上限会减少编码帧数 | 快速运动可能不连贯；源帧率不高于目标时不补帧 |
| 峰值码率：不限 / 2M / 4M / 6M / 自定义 | 较低上限可限制复杂片段大小 | 低上限可能在运动、噪点和 4K 中明显损失质量 |

## 音频转码与视频音频提取

| 提取格式 | 默认扩展名 | 说明 |
|:--|:--|:--|
{extract_rows}

- **音频提取**（整合自 `video2sound.py`）：支持直接无损分离视频中的音频流（若容器不兼容则自动回退重编码为 AAC 192k），可选择输出到**源文件同目录**或**共用输出目录**；全部提取核对无误后，才允许手动确认删除源视频（默认移入系统回收站，可在“设置与日志”中切换）。
- **音频转码**：支持 MP3、AAC、Opus、Ogg Vorbis、FLAC、WAV，可通过采样率与目标码率控制体积。

## 图像压缩：预设与像素校验

| 预设 | 格式 | 质量 | 强度 | 像素无损 | 压缩效果与质量损失 |
|:--|:--|:--|--:|--:|:--|
{image_methods}

- 开启 **像素无损** 时，JPEG XL、PNG、WebP 会在编码后解码并与源图首帧逐字节核对，通过才发布。

## 图像去重与视频去重

- **图像去重（PicMatch 引擎）**：索引图像 → 计算 pHash 与直方图指纹 → 写入 SQLite 缓存 (`data.db`) → 候选检索 → 严格验证（SSIM、MAE、边缘不匹配率、局部窗口变化）→ 两两保守安全分组（杜绝传递链误删）。
- **视频去重（多帧感知哈希引擎）**：
  - 按时长（8 个固定相对时间点 `10%–90%`）通过 FFmpeg 抽取代表帧，计算 64 位 DCT pHash、HSV 颜色直方图与 32×32 缩略图，并生成 4 帧拼接预览缓存至 `data.db`。
  - 先按时长与宽高比筛选候选，再在多帧序列上容忍轻微关键帧偏移（±1 抽帧位）联合校验 pHash、直方图相关性、MAE 与 SSIM，按两两匹配构建保守安全组。
  - **清晰度保留排序**：按 **分辨率（总像素） → 帧率 → 码率 → 文件体积** 从高到低排列，自动清理与人工审核默认保留清晰度最高的版本。
- **删除保护**：人工审核可逐组预览并直接调用系统播放器播放核对；自动或手动清理前均会重新核对文件大小与纳秒级修改时间，默认移入系统回收站。

## 数据目录与日志

- 所有配置（`settings.json`）、任务队列（`queue.json`）、断点缓存（`checkpoints/`）、图像指纹与审核数据库（`data.db`）以及运行日志（`logs/`）统一保存在用户本地数据目录（Windows 下为 `%LOCALAPPDATA%\\MediaSlim`），升级不丢失数据。
"""
