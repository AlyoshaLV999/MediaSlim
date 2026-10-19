"""Conservative compression guidance derived from probed source metadata."""

import math
from dataclasses import dataclass

from transcode.video.core import is_target_codec, parse_bitrate
from transcode.media.info import VideoInfo, format_media_size
from transcode.config.presets import METHOD_PRESETS


@dataclass(frozen=True)
class CompressionAdvice:
    """Plain text for the selected source, current controls, and a conditional size scenario."""

    source: str
    recommendation: str
    expectation: str


def build_compression_advice(
    info: VideoInfo,
    target_codec: str,
    method_key: str,
    quality: int,
    target_fps: float | None,
    max_bitrate: str | None,
    selected_speed: str | None = None,
) -> CompressionAdvice:
    """Describe useful tradeoffs without claiming a CRF/CQ output size is predictable.

    The size scenario is shown only when an explicit peak limit is below a
    measured video-stream average; it assumes that limit is also the output
    average and that non-video data stays the same.
    """
    if target_codec not in {"h265", "av1"}:
        raise ValueError(f"Unsupported target codec: {target_codec}")
    method = METHOD_PRESETS.get(method_key, METHOD_PRESETS["cpu-balanced"])
    try:
        source_rate = float(info.bitrate_bps) if info.bitrate_bps is not None else 0.0
    except (TypeError, ValueError, OverflowError):
        source_rate = 0.0
    if not math.isfinite(source_rate) or source_rate <= 0:
        source_rate = 0.0
    try:
        source_size = float(info.size_bytes) if info.size_bytes is not None else 0.0
    except (TypeError, ValueError, OverflowError):
        source_size = 0.0
    if not math.isfinite(source_size) or source_size <= 0:
        source_size = 0.0
    codec_label = (info.codec or "编码未知").upper()
    details = [codec_label]
    if info.width and info.height:
        details.append(f"{info.width}×{info.height}")
    if info.fps and math.isfinite(info.fps):
        details.append(f"{info.fps:g} fps")
    if source_rate:
        rate_kind = "总均码" if info.bitrate_is_total else "视频均码"
        details.append(f"{rate_kind} {source_rate / 1_000_000:.2g} Mbps")
    if info.size_bytes is not None and info.size_bytes >= 0:
        details.append(format_media_size(info.size_bytes))
    source = " · ".join(details)

    default_quality = method.quality(target_codec)
    quality_name = "CQ" if method.hardware else "CRF"
    starting_point = (
        f"若要转码，可从{method.label}（{method.speed}）、{quality_name} {default_quality}、"
        "原帧率、峰值不限开始试转 30–60 秒。"
    )
    if info.codec and is_target_codec(info.codec, target_codec):
        recommendation = "源视频已经是目标编码；若没有降帧或兼容性需求，优先保留原片。" + starting_point
    elif info.codec == "av1" and target_codec == "h265":
        recommendation = "AV1 转 H.265 适合兼容性需求，体积未必会变小。" + starting_point
    elif info.codec:
        recommendation = starting_point + " 检查运动、文字和暗部。"
    else:
        recommendation = "未探测到源视频编码，先确认文件可解码。" + starting_point

    if quality >= default_quality + 4:
        recommendation += " 当前质量值偏高，体积可能更小，但涂抹和色带风险增加。"
    elif quality <= default_quality - 4:
        recommendation += " 当前质量值偏低，细节通常更好，但输出可能更大。"

    speed_order = ("ultrafast", "superfast", "veryfast", "faster", "fast",
                   "medium", "slow", "slower", "veryslow")
    if selected_speed in speed_order and selected_speed != method.speed:
        if speed_order.index(selected_speed) > speed_order.index(method.speed):
            recommendation += " 当前速度档更慢，编码时间会增加，压缩效率可能改善。"
        else:
            recommendation += " 当前速度档更快，编码时间可能缩短，但文件可能更大。"

    fps_is_limited = (
        target_fps is not None and math.isfinite(target_fps) and target_fps > 0
        and info.fps is not None and math.isfinite(info.fps)
        and info.fps > target_fps + 0.5
    )
    if fps_is_limited:
        recommendation += f" {info.fps:g}→{target_fps:g} fps 会减少帧数，运动流畅度可能下降。"

    cap = parse_bitrate(max_bitrate) if max_bitrate else None
    video_rate = source_rate if source_rate and not info.bitrate_is_total else None
    if max_bitrate and cap is None:
        recommendation += " 当前峰值码率输入无效，修正后才能评估限制。"
    elif cap and video_rate and video_rate <= cap:
        recommendation += " 源视频平均码率已低于所选上限，程序通常会跳过该码率限制。"
    elif cap and info.width and info.height and info.width * info.height >= 3840 * 2160 and cap < 6_000_000:
        recommendation += " 对 4K 使用此码率上限可能明显损失细节。"

    if info.codec and is_target_codec(info.codec, target_codec):
        trend = "同编码再次压缩不保证变小，还会产生二次画质损失。"
    elif info.codec in {"h264", "avc1", "mpeg4", "vp8"}:
        trend = "转向目标编码有缩小体积的机会，但源素材已压缩过，效果取决于画面。"
    else:
        trend = "压缩趋势取决于原有编码与画面复杂度。"
    expectation = (
        trend + "CRF/CQ 不固定输出码率，无法只凭源信息可靠预测成片大小；"
        "建议用短片实测，再按结果判断是否批量转换。"
    )
    if (cap and video_rate and video_rate > cap and info.duration_seconds
            and math.isfinite(info.duration_seconds) and source_size):
        video_bytes = video_rate * info.duration_seconds / 8
        if 0 < video_bytes <= source_size * 1.05:
            other_bytes = max(0.0, source_size - video_bytes)
            scenario_bytes = cap * info.duration_seconds / 8 + other_bytes
            if math.isfinite(scenario_bytes):
                expectation = (
                    f"条件演算：若输出视频平均码率恰为 {cap / 1_000_000:g} Mbps，"
                    f"其他流大小不变，总文件约 {format_media_size(scenario_bytes)}。"
                    "峰值上限不等于平均码率；实际体积和画质仍须试转确认。"
                )
    return CompressionAdvice(source, recommendation, expectation)
