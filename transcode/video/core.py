import json
import math
import re
import shutil
import subprocess
from pathlib import Path
from typing import Optional



VIDEO_EXTENSIONS = {
    ".mp4", ".mkv", ".avi", ".mov", ".wmv", ".flv", ".webm",
    ".m4v", ".ts", ".mts", ".m2ts", ".3gp", ".mpeg", ".mpg"
}
MOV_CONTAINER_EXTENSIONS = frozenset({"mp4", "mov", "m4v", "3gp"})
VIDEO_CONTAINER_CODEC_ERRORS = {
    ("webm", "h265"): "WebM 封装不支持 H.265；请选择 AV1 编码，或改用 MP4/MKV 封装。",
    ("wmv", "h265"): "ASF/WMV 封装不支持 H.265；请选择 AV1 编码，或改用 MP4/MKV 封装。",
    ("mov", "av1"): "MOV 封装不支持 AV1；请选择 H.265，或改用 MP4/MKV 封装。",
    ("3gp", "h265"): "3GP 封装不支持 H.265；请改用 MP4/MKV 封装。",
    ("3gp", "av1"): "3GP 封装不支持 AV1；请改用 MP4/MKV 封装。",
}

# 大致按压缩效率从低到高排列。这里只用于提示和默认跳过策略，不代表绝对画质/体积结果。
CODEC_EFFICIENCY_RANK = {
    "mpeg2video": 10,
    "mpeg4": 20,
    "msmpeg4v3": 20,
    "h263": 20,
    "flv1": 20,
    "h264": 40,
    "avc1": 40,
    "vp8": 45,
    "hevc": 60,
    "h265": 60,
    "vp9": 65,
    "av1": 80,
}

TARGET_CODEC_ALIASES = {
    "h265": {"hevc", "h265"},
    "av1": {"av1"},
}

TARGET_ENCODER = {
    "h265": "libx265",
    "av1": "libsvtav1",
}
AVAILABLE_ENCODERS = {
    "h265": frozenset({"libx265", "hevc_nvenc"}),
    "av1": frozenset({"libsvtav1", "av1_nvenc"}),
}

# libsvtav1 的 preset 是整数；沿用 CLI/场景预设的速度名称时转换为近似档位。
AV1_PRESET_BY_NAME = {
    "ultrafast": 13,
    "superfast": 12,
    "veryfast": 11,
    "faster": 10,
    "fast": 9,
    "medium": 8,
    "slow": 6,
    "slower": 4,
    "veryslow": 2,
}

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_OUTPUT_DIR = PROJECT_ROOT / "output"

DEFAULT_CRF = 26
DEFAULT_PRESET = "medium"

# 转码卡住判定：有效进度和输出文件大小均未变化超过此时间，则视为卡住。
STUCK_TIMEOUT_SECONDS = 300  # 5 分钟
PROGRESS_POLL_INTERVAL_SECONDS = 1.0
PROCESS_TERMINATE_GRACE_SECONDS = 10

# 当提示“源编码已是同级或更高压缩效率”时，等待用户输入的秒数。
# 超时未输入则按默认值（N，即跳过高压缩效率源视频）处理。
EFFICIENT_ACTION_TIMEOUT_SECONDS = 10

# 码率字符串校验：整数或小数 + 可选单位（k/K/m/M/g/G）。
# 若无单位，ffmpeg 会按 bit/s 解析，因此强烈建议用户带单位（如 4M、4000k）。
_BITRATE_PATTERN = re.compile(r"^(\d+(?:\.\d+)?)([kKmMgG]?)$")

# 面向常见视频类型的推荐参数组合。
# 设计目标：在“可接受的观感”前提下，尽量缩小体积。
# - crf: 质量参数（越小越清晰、体积越大）
# - preset: 通用速度名称；AV1 转换为 libsvtav1 所需数值。
# - fps: 输出帧率上限；None 表示保持源帧率
# - max_bitrate: 视频峰值码率上限；和 CRF 一起用时相当于“受限 CRF”，可防止高运动/高噪点场景体积失控
VIDEO_PROFILES: dict[str, dict] = {
    "mmd": {
        "description": (
            "MMD / 3D 舞蹈动画：源常为 60fps，降到 30fps 观感几乎无损，"
            "配合 4Mbps 上限即可"
        ),
        "crf": 26,
        "preset": "medium",
        "fps": 30.0,
        "max_bitrate": "4M",
    },
    "vlog": {
        "description": (
            "室内 / 室外 Vlog：手持运镜为主，30fps + 6Mbps 上限即可保证观感"
        ),
        "crf": 25,
        "preset": "medium",
        "fps": 30.0,
        "max_bitrate": "6M",
    },
    "live-action": {
        "description": (
            "真人直播 / 录播：构图稳定，30fps + 4Mbps 上限即可"
        ),
        "crf": 26,
        "preset": "medium",
        "fps": 30.0,
        "max_bitrate": "4M",
    },
    "vtuber": {
        "description": (
            "VTuber 直播 / 录播：大面积静态画面，30fps + 3Mbps 上限即可保持观感"
        ),
        "crf": 27,
        "preset": "medium",
        "fps": 30.0,
        "max_bitrate": "3M",
    },
    "anime": {
        "description": (
            "2D 番剧 / 动画：线条与色块为主，保留原帧率，用 slow preset 换取更高压缩率"
        ),
        "crf": 24,
        "preset": "slow",
        "fps": 30.0,
        "max_bitrate": "4M",
    },
    "screen-recording": {
        "description": (
            "录屏 / 教程：大量静态区域，30fps + 2Mbps 上限足够"
        ),
        "crf": 28,
        "preset": "medium",
        "fps": 30.0,
        "max_bitrate": "2M",
    },
}

_PROFILES_EPILOG = """
推荐场景预设（--profile，未显式指定的 crf / preset / fps / max-bitrate 会被填入）：
  mmd               MMD / 3D 舞蹈动画：60fps 降到 30fps，CRF 26，4Mbps 上限
  vlog              室内 / 室外 Vlog：30fps，CRF 25，6Mbps 上限
  live-action       真人直播 / 录播：30fps，CRF 26，4Mbps 上限
  vtuber            VTuber 直播 / 录播：30fps，CRF 27，3Mbps 上限
  anime             2D 番剧 / 动画：30fps 上限（若源更低则自动跳过），CRF 24，slow，4Mbps 上限
  screen-recording  录屏 / 教程：30fps，CRF 28，2Mbps 上限

编码器 preset（--preset）：
  ultrafast / superfast / veryfast / faster / fast / medium / slow / slower / veryslow
  说明：medium 为默认平衡档；追求体积用 slow / slower；追求速度用 fast / veryfast。
        AV1 的 libsvtav1 使用数值 preset（0 慢，13 快）；上述名称会映射到数值，也可直接指定 0–13。

关于 --fps 与 --max-bitrate：
  --fps        通过 fps 滤镜降低输出帧率。若源帧率已不高于目标值，则自动跳过降帧。
               例如 60fps 源 + --fps 30 约可让帧数减半，是压缩体积最有效的手段之一。
  --max-bitrate 视频峰值码率上限（与 CRF 同时生效，形成“受限 CRF”）。
               适合高运动 / 高噪点内容，防止 CRF 反而生成超大文件。
               若源视频平均码率已不高于该上限，则自动跳过码率限制，按 CRF 正常编码。
               示例："4M"、"6000k"。
"""


class UserCancelled(Exception):
    pass


class TranscodeStuck(Exception):
    """转码进度长时间未变化，判定为卡住。"""
    pass


def run_command(command: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(
        command,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
    )


def command_exists(name: str) -> bool:
    return shutil.which(name) is not None


def resolve_encoder(codec: str, encoder: str | None = None) -> str:
    """Resolve an encoder compatible with the selected output codec."""
    if codec not in AVAILABLE_ENCODERS:
        raise ValueError(f"不支持的目标编码格式: {codec}")
    selected = encoder or TARGET_ENCODER[codec]
    if selected not in AVAILABLE_ENCODERS[codec]:
        raise ValueError(f"编码器 {selected} 与目标格式 {codec} 不匹配")
    return selected


def ensure_tools(codec: str, encoder: str | None = None) -> None:
    """Check that FFmpeg and FFprobe exist and FFmpeg lists the chosen encoder."""
    missing_tools = [name for name in ("ffmpeg", "ffprobe") if not command_exists(name)]
    if missing_tools:
        raise RuntimeError(f"缺少必要命令: {', '.join(missing_tools)}。请先安装 FFmpeg。")

    selected = resolve_encoder(codec, encoder)
    result = run_command(["ffmpeg", "-hide_banner", "-encoders"])
    if result.returncode != 0:
        raise RuntimeError("无法读取 ffmpeg 编码器列表。")

    if not re.search(rf"^\s*V\S*\s+{re.escape(selected)}\s", result.stdout, re.M):
        raise RuntimeError(f"当前 FFmpeg 不支持编码器 {selected}，请安装包含该编码器的版本。")


def ffprobe_json(video_path: Path) -> Optional[dict]:
    command = [
        "ffprobe",
        "-v", "error",
        "-print_format", "json",
        "-show_format",
        "-show_streams",
        str(video_path),
    ]
    result = run_command(command)
    if result.returncode != 0:
        return None

    try:
        return json.loads(result.stdout)
    except json.JSONDecodeError:
        return None


def get_video_stream(info: dict) -> Optional[dict]:
    for stream in info.get("streams", []):
        if stream.get("codec_type") == "video":
            return stream
    return None


def get_audio_streams(info: dict) -> list[dict]:
    return [stream for stream in info.get("streams", []) if stream.get("codec_type") == "audio"]


def get_subtitle_streams(info: dict) -> list[dict]:
    return [stream for stream in info.get("streams", []) if stream.get("codec_type") == "subtitle"]


def parse_fps(rate: str) -> Optional[float]:
    if not rate or rate == "0/0":
        return None

    if "/" in rate:
        numerator, denominator = rate.split("/", 1)
        try:
            numerator_float = float(numerator)
            denominator_float = float(denominator)
            if denominator_float == 0:
                return None
            result = numerator_float / denominator_float
            return result if math.isfinite(result) and result > 0 else None
        except ValueError:
            return None

    try:
        result = float(rate)
        return result if math.isfinite(result) and result > 0 else None
    except ValueError:
        return None


def get_duration(info: dict) -> Optional[float]:
    """Return playable duration, normalizing Matroska's absolute end timestamp."""
    format_info = info.get("format", {})
    duration = format_info.get("duration")
    if duration is None:
        return None

    try:
        result = float(duration)
        if not math.isfinite(result):
            return None
        format_name = format_info.get("format_name", "")
        if isinstance(format_name, str) and any(
            name in format_name.split(",") for name in ("matroska", "webm")
        ):
            try:
                start_time = float(format_info.get("start_time", 0) or 0)
            except (TypeError, ValueError):
                start_time = 0.0
            if math.isfinite(start_time):
                result -= start_time
        return result if result > 0 else None
    except (TypeError, ValueError):
        return None


def get_codec_name(info: dict) -> Optional[str]:
    stream = get_video_stream(info)
    if not stream:
        return None
    codec = stream.get("codec_name")
    return codec.lower() if isinstance(codec, str) else None


def is_target_codec(codec_name: Optional[str], target_codec: str) -> bool:
    return codec_name in TARGET_CODEC_ALIASES[target_codec]


def codec_rank(codec_name: Optional[str]) -> int:
    if not codec_name:
        return 0
    return CODEC_EFFICIENCY_RANK.get(codec_name, 0)


def target_rank(target_codec: str) -> int:
    return max(CODEC_EFFICIENCY_RANK[name] for name in TARGET_CODEC_ALIASES[target_codec])


def should_warn_efficiency(source_codec: Optional[str], target_codec: str) -> bool:
    """源视频若已经是同级或更高压缩效率编码，则提醒用户确认。"""
    if not source_codec:
        return False
    return codec_rank(source_codec) >= target_rank(target_codec)


def parse_bitrate(bitrate: str) -> Optional[float]:
    """
    将 ffmpeg 码率字符串解析为比特每秒。

    支持单位 k/K, m/M, g/G；无单位视为 bit/s。
    采用 1000 进制（与 ffmpeg 内部一致）。

    :param bitrate: 码率字符串，如 "4M"、"4000k"、"1500000"。
    :return: 比特每秒数值；格式无效时返回 None。
    """
    normalized = bitrate.strip()
    if len(normalized) > 64:
        return None
    match = _BITRATE_PATTERN.match(normalized)
    if not match:
        return None
    value = float(match.group(1))
    if not math.isfinite(value) or value <= 0:
        return None
    unit = match.group(2).lower()
    multiplier = {"k": 1000, "m": 1000 ** 2, "g": 1000 ** 3}.get(unit, 1)
    result = value * multiplier
    return result if math.isfinite(result) else None


def get_source_video_bitrate(info: dict, input_path: Path) -> Optional[float]:
    """
    估算源视频的视频码率（bit/s）。

    优先使用视频流的 bit_rate；若不可用，则使用格式总码率；
    若仍不可用，则根据文件大小与时长计算总平均码率（包含音频，近似作为视频码率上限）。

    :param info: ffprobe 返回的源文件信息。
    :param input_path: 源文件路径，用于回退计算文件大小。
    :return: 估算的视频码率（bit/s）；无法估算时返回 None。
    """
    video_stream = get_video_stream(info)
    if video_stream:
        bit_rate = video_stream.get("bit_rate")
        if bit_rate and bit_rate != "N/A":
            try:
                return float(bit_rate)
            except ValueError:
                pass

    format_bit_rate = info.get("format", {}).get("bit_rate")
    if format_bit_rate and format_bit_rate != "N/A":
        try:
            return float(format_bit_rate)
        except ValueError:
            pass

    duration = get_duration(info)
    if duration and duration > 0 and input_path.exists():
        file_size = input_path.stat().st_size
        # 总平均码率（包含音频），近似作为视频码率上限
        return file_size * 8 / duration

    return None


def is_already_target(
    source_info: dict,
    input_path: Path,
    codec: str,
    target_fps: Optional[float],
    max_bitrate: Optional[str],
) -> tuple[bool, str]:
    """
    判断源视频是否已经满足所有转码目标，无需再次转码。

    检查项：
    - 视频编码是否为目标编码；
    - 若指定了目标帧率，源帧率是否已不高于目标帧率；
    - 若指定了最大码率，源视频平均码率是否已不高于该上限。

    :param source_info: ffprobe 读取的源文件信息。
    :param input_path: 源文件路径，用于估算码率。
    :param codec: 目标编码，取值 "h265" 或 "av1"。
    :param target_fps: 用户请求的目标帧率；None 表示不限制。
    :param max_bitrate: 用户请求的峰值码率上限；None 表示不限制。
    :return: (是否已满足, 说明文字)。
    """
    source_codec = get_codec_name(source_info)
    if not is_target_codec(source_codec, codec):
        return False, f"源编码 {source_codec} 不是目标编码 {codec}"

    reasons = [f"编码已是 {source_codec}"]

    # 检查帧率
    source_video_stream = get_video_stream(source_info)
    source_fps = None
    if source_video_stream:
        source_fps = parse_fps(source_video_stream.get("avg_frame_rate", ""))

    if target_fps is not None:
        if source_fps is None:
            return False, "无法读取源视频帧率，无法确认是否满足目标帧率"
        if source_fps > target_fps + 0.5:
            return False, f"源帧率 {source_fps:.2f} 高于目标 {target_fps:.2f}"
        reasons.append(f"帧率 {source_fps:.2f} <= 目标 {target_fps:.2f}")

    # 检查码率
    if max_bitrate is not None:
        target_bitrate = parse_bitrate(max_bitrate)
        if target_bitrate is None:
            return False, f"无法解析目标码率 {max_bitrate}"

        source_bitrate = get_source_video_bitrate(source_info, input_path)
        if source_bitrate is None:
            return False, "无法估算源视频码率，无法确认是否满足目标码率上限"
        if source_bitrate > target_bitrate:
            return False, (
                f"源视频平均码率 {source_bitrate / 1e6:.2f} Mbps "
                f"高于目标上限 {target_bitrate / 1e6:.2f} Mbps"
            )
        reasons.append(
            f"平均码率 {source_bitrate / 1e6:.2f} Mbps "
            f"<= 目标上限 {target_bitrate / 1e6:.2f} Mbps"
        )

    return True, "；".join(reasons) + "，无需转码"


def collect_videos(input_path: Path, include_sub_dirs: bool, output_dir: Path) -> list[Path]:
    if input_path.is_file():
        return [input_path] if input_path.suffix.lower() in VIDEO_EXTENSIONS else []

    if not input_path.is_dir():
        return []

    output_dir_resolved = output_dir.resolve()
    pattern = "**/*" if include_sub_dirs else "*"
    videos = []
    for path in input_path.glob(pattern):
        if not path.is_file() or path.suffix.lower() not in VIDEO_EXTENSIONS:
            continue
        try:
            # 避免递归时把本脚本 output 目录中的旧结果再次转码。
            path.resolve().relative_to(output_dir_resolved)
            continue
        except ValueError:
            videos.append(path)

    return sorted(videos)


def resolve_video_container(container: str, source_path: Path | None = None) -> str:
    """Resolve MP4/MKV selection or retain a supported source file extension."""
    if container == "source":
        if source_path is None:
            raise ValueError("匹配源格式时必须提供源文件路径")
        source_extension = source_path.suffix.lower()
        if source_extension not in VIDEO_EXTENSIONS:
            raise ValueError(f"无法匹配不支持的源格式: {source_extension or '（无扩展名）'}")
        return source_extension[1:]
    if f".{container}" not in VIDEO_EXTENSIONS:
        raise ValueError(f"不支持的输出封装格式: {container}")
    return container


def validate_video_container_codec(container: str, codec: str) -> None:
    """Reject container/codec combinations that FFmpeg cannot mux reliably."""
    message = VIDEO_CONTAINER_CODEC_ERRORS.get((container, codec))
    if message:
        raise ValueError(message)


def unique_output_path(input_path: Path, output_dir: Path, container: str = "mp4") -> Path:
    extension = resolve_video_container(container, input_path)
    output_path = output_dir / f"{input_path.stem}.{extension}"

    if not output_path.exists():
        return output_path

    index = 1
    while True:
        candidate = output_dir / f"{input_path.stem}_{index}.{extension}"
        if not candidate.exists():
            return candidate
        index += 1


def unique_archive_path(input_path: Path, container: str = "mp4") -> Path:
    extension = resolve_video_container(container, input_path)
    archive_target = input_path.parent / f"{input_path.stem}.{extension}"
    if archive_target != input_path and not archive_target.exists():
        return archive_target

    index = 1
    while True:
        suffix = "_transcoded" if index == 1 else f"_transcoded_{index}"
        candidate = input_path.parent / f"{input_path.stem}{suffix}.{extension}"
        if not candidate.exists():
            return candidate
        index += 1


def format_size(size_bytes: int) -> str:
    gb = 1024 ** 3
    mb = 1024 ** 2

    if abs(size_bytes) >= gb:
        return f"{size_bytes / gb:.2f} GB"
    return f"{size_bytes / mb:.2f} MB"


def format_savings(source_size: int, output_size: int) -> str:
    """
    将源文件与输出文件的大小差格式化为"百分比（大小）"形式。

    用于日志、结果摘要与归档信息中，同时展示相对节省比例和绝对节省体积，
    例如 ``"29.7%（399.00 MB）"``。

    :param source_size: 原始文件大小（字节）。
    :param output_size: 转码输出文件大小（字节）。
    :return: 形如 ``"29.7%（399.00 MB）"`` 的字符串；
        当任一大小缺失或为 0 时返回 ``"-"``。
    """
    if not source_size or not output_size:
        return "-"
    saved_size = source_size - output_size
    save_ratio = saved_size / source_size
    return f"{save_ratio:.1%}（{format_size(saved_size)}）"


def double_bitrate(bitrate: str) -> str:
    """
    返回 ffmpeg 码率字符串的两倍（保留原单位）。

    ffmpeg 中 ``-bufsize`` 惯例取 ``-maxrate`` 的 2 倍，用于平滑码率波动。
    这里只用最简单的数值翻倍，避免引入额外的单位换算。

    :param bitrate: ffmpeg 可识别的码率字符串，例如 "4M"、"4000k"、"1500000"。
    :return: 数值翻倍、单位保持的码率字符串。
    :raises ValueError: 输入不符合码率格式时抛出。
    """
    match = _BITRATE_PATTERN.match(bitrate.strip())
    if not match:
        raise ValueError(f"无效码率格式: {bitrate!r}，示例: 4M、4000k、1500")
    value = float(match.group(1))
    if not math.isfinite(value) or value <= 0:
        raise ValueError(f"无效码率: {bitrate!r}")
    unit = match.group(2)
    return f"{value * 2:g}{unit}"


def resolve_encoder_preset(codec: str, preset: str, encoder: str | None = None) -> str:
    """Map shared speed labels to the selected encoder's preset syntax.

    AV1 additionally accepts explicit integer presets from 0 (slow) to 13
    (fast); NVENC accepts p1–p7. H.265 software retains pass-through behavior.
    """
    selected = resolve_encoder(codec, encoder)
    if selected.endswith("_nvenc"):
        nvenc_presets = {
            "ultrafast": "p1", "superfast": "p1", "veryfast": "p2",
            "faster": "p3", "fast": "p3", "medium": "p5",
            "slow": "p6", "slower": "p7", "veryslow": "p7",
        }
        normalized = preset.strip().lower()
        if normalized in nvenc_presets:
            return nvenc_presets[normalized]
        if re.fullmatch(r"p[1-7]", normalized):
            return normalized
        raise ValueError(f"NVENC 预设无效: {preset!r}，请使用速度名称或 p1–p7")
    if codec != "av1":
        return preset
    normalized = preset.strip().lower()
    if normalized in AV1_PRESET_BY_NAME:
        return str(AV1_PRESET_BY_NAME[normalized])
    try:
        number = int(normalized)
    except ValueError as error:
        raise ValueError(f"AV1 预设无效: {preset!r}，请使用速度名称或 0–13") from error
    if not 0 <= number <= 13:
        raise ValueError(f"AV1 预设超出范围: {preset!r}，应为 0–13")
    return str(number)


def resolve_effective_fps(
    source_fps: Optional[float],
    target_fps: Optional[float],
) -> Optional[float]:
    """
    计算实际生效的目标帧率。

    - 用户未指定 ``target_fps``：返回 None（保持源帧率）。
    - 源帧率已不高于目标帧率（降帧无意义）：返回 None，避免向上插帧。
    - 否则返回 ``target_fps``，表示需要应用 ``fps`` 滤镜。

    :param source_fps: 源视频平均帧率；无法解析时为 None。
    :param target_fps: 用户请求的输出帧率；未请求时为 None。
    :return: 需要应用的目标帧率，或 None 表示不改变帧率。
    """
    if target_fps is None:
        return None
    if source_fps is not None and source_fps <= target_fps + 0.5:
        return None
    return target_fps


def resolve_effective_max_bitrate(
    source_info: dict,
    input_path: Path,
    max_bitrate: Optional[str],
) -> Optional[str]:
    """
    计算实际生效的视频峰值码率上限。

    ``--max-bitrate`` 表示上限而不是目标值：若源视频平均码率已经不高于该上限，
    再施加 maxrate 没有意义，反而可能不必要地约束 CRF 编码。此时返回 None，
    让 ffmpeg 按 CRF 正常编码，尽可能匹配源视频已有的低码率水平。

    :param source_info: ffprobe 读取的源文件信息。
    :param input_path: 源文件路径，用于在 ffprobe 缺少码率字段时估算。
    :param max_bitrate: 用户请求的峰值码率上限；None 表示不限制。
    :return: 需要传给 ffmpeg 的 maxrate 字符串；None 表示不应用码率上限。
    """
    if max_bitrate is None:
        return None

    target_bitrate = parse_bitrate(max_bitrate)
    if target_bitrate is None:
        # 参数校验阶段应已拦截；这里保守保留原限制，避免静默放宽用户约束。
        return max_bitrate

    source_bitrate = get_source_video_bitrate(source_info, input_path)
    if source_bitrate is not None and source_bitrate <= target_bitrate:
        return None

    return max_bitrate


def build_ffmpeg_command(
    input_path: Path,
    output_path: Path,
    codec: str,
    crf: int,
    preset: str,
    fps: Optional[float] = None,
    max_bitrate: Optional[str] = None,
    encoder: str | None = None,
    container: str = "mp4",
) -> list[str]:
    """
    构造 ffmpeg 转码命令。

    :param input_path: 源视频路径。
    :param output_path: 目标输出路径；扩展名应与 container 一致。
    :param codec: 目标编码，取值 "h265" 或 "av1"。
    :param crf: 软件编码器使用 CRF，NVENC 使用 CQ；值越小越清晰。
    :param preset: 通用速度名称；AV1 也允许 0–13 的数值。
    :param fps: 实际生效的目标输出帧率；None 表示保持源帧率。
    :param max_bitrate: 实际生效的视频峰值码率上限（如 "4M"）；None 表示不做码率限制。
        调用方应先用 resolve_effective_max_bitrate 根据源码率判断是否确实需要限制。
    :param encoder: 可选 FFmpeg 编码器名称；None 时沿用原来的软件编码器。
    :param container: 输出封装格式；默认 MP4，也支持 MKV 或匹配受支持的源扩展名。
    :return: 完整 ffmpeg 命令参数列表。
    """
    video_codec = resolve_encoder(codec, encoder)
    resolved_container = resolve_video_container(container, input_path)
    validate_video_container_codec(resolved_container, codec)
    if output_path.suffix.lower() != f".{resolved_container}":
        raise ValueError("输出文件扩展名与所选封装格式不一致")
    hardware = video_codec.endswith("_nvenc")
    if not (1 <= crf <= 51 if hardware else 0 <= crf <= 63):
        raise ValueError("NVENC CQ 应在 1–51 之间" if hardware else "CRF 应在 0–63 之间")

    resolved_preset = resolve_encoder_preset(codec, preset, video_codec)
    command: list[str] = [
        "ffmpeg",
        "-y",
        "-hide_banner",
        "-nostats",
        "-progress", "pipe:1",
        "-i", str(input_path),
        "-map", "0",
        "-c:v", video_codec,
        "-preset", resolved_preset,
    ]

    if hardware:
        command += ["-rc", "vbr", "-cq", str(crf), "-b:v", "0"]
        if resolved_preset == "p7":
            # The slowest NVENC profile spends more GPU time on quality-focused rate control.
            command += ["-tune", "hq", "-multipass", "fullres"]
    else:
        command += ["-crf", str(crf)]

    if fps is not None:
        command += ["-vf", f"fps={fps:g}"]

    if max_bitrate is not None:
        command += [
            "-maxrate", max_bitrate,
            "-bufsize", double_bitrate(max_bitrate),
        ]

    mov_container = resolved_container in MOV_CONTAINER_EXTENSIONS
    command += ["-c:a", "copy", "-c:s", "mov_text" if mov_container else "copy",
                "-map_metadata", "0"]
    if mov_container:
        command += ["-movflags", "+faststart"]
    command.append(str(output_path))
    return command


def nearly_equal(left: Optional[float], right: Optional[float], tolerance: float) -> bool:
    if left is None or right is None:
        return False
    return abs(left - right) <= tolerance


def validate_output(
    source_info: dict,
    output_info: dict,
    expected_fps: Optional[float] = None,
) -> tuple[bool, list[str]]:
    """
    校验转码输出是否符合预期。

    :param source_info: ffprobe 读取的源文件信息。
    :param output_info: ffprobe 读取的输出文件信息。
    :param expected_fps: 若指定，表示用户显式要求的目标帧率；
        校验时会和该目标比较，而不是和源帧率比较。
    :return: (是否通过, 错误信息列表)。
    """
    errors = []

    source_stream = get_video_stream(source_info)
    output_stream = get_video_stream(output_info)

    if not source_stream or not output_stream:
        return False, ["无法读取视频流"]

    source_width = source_stream.get("width")
    source_height = source_stream.get("height")
    output_width = output_stream.get("width")
    output_height = output_stream.get("height")

    if source_width != output_width or source_height != output_height:
        errors.append(f"分辨率不一致: 原始 {source_width}x{source_height}, 输出 {output_width}x{output_height}")

    source_fps = parse_fps(source_stream.get("avg_frame_rate", ""))
    output_fps = parse_fps(output_stream.get("avg_frame_rate", ""))

    if expected_fps is not None:
        # 用户主动降帧：校验输出是否贴近目标帧率。
        # 容差放宽到 1.0，以覆盖 fps 滤镜在 NTSC 内容上的 29.97/30 舍入。
        if not nearly_equal(expected_fps, output_fps, 1.0):
            errors.append(
                f"输出帧率 {output_fps} 与目标帧率 {expected_fps} 不一致"
            )
    elif not nearly_equal(source_fps, output_fps, 0.2):
        errors.append(f"帧率不一致: 原始 {source_fps}, 输出 {output_fps}")

    source_duration = get_duration(source_info)
    output_duration = get_duration(output_info)

    if not nearly_equal(source_duration, output_duration, 1.0):
        errors.append(f"时长不一致: 原始 {source_duration}, 输出 {output_duration}")

    source_audio_count = len(get_audio_streams(source_info))
    output_audio_count = len(get_audio_streams(output_info))
    if source_audio_count != output_audio_count:
        errors.append(f"音频流数量不一致: 原始 {source_audio_count}, 输出 {output_audio_count}")

    source_subtitle_count = len(get_subtitle_streams(source_info))
    output_subtitle_count = len(get_subtitle_streams(output_info))
    if source_subtitle_count != output_subtitle_count:
        errors.append(
            f"字幕流数量不一致: 原始 {source_subtitle_count}, 输出 {output_subtitle_count}"
        )

    return len(errors) == 0, errors


def format_media_speed(media_seconds_per_second: float) -> str:
    if media_seconds_per_second >= 3600:
        return f"{media_seconds_per_second / 3600:.2f} 小时/s"
    if media_seconds_per_second >= 60:
        return f"{media_seconds_per_second / 60:.2f} 分钟/s"
    return f"{media_seconds_per_second:.2f} 秒/s"



