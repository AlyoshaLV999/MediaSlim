"""Extract audio tracks from video files, with stream-copy and AAC fallback."""

from __future__ import annotations

import logging
import os
import shutil
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from send2trash import send2trash

from mediaslim.audio.core import _bounded_output_stem, probe_audio
from mediaslim.media.info import VideoInfo, probe_media
from mediaslim.video.archive import _publish_unoccupied
from mediaslim.video.core import (
    VIDEO_EXTENSIONS,
    UserCancelled,
    collect_videos,
    ffprobe_json,
    get_audio_streams,
)
from mediaslim.video.process import ProcessControl, run_ffmpeg_with_progress

LOG = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class ExtractFormat:
    """Output format specification for video-to-audio extraction."""

    key: str
    label: str
    extension: str
    description: str


EXTRACT_FORMATS: dict[str, ExtractFormat] = {
    "copy": ExtractFormat(
        "copy",
        "无损直出",
        ".aac",
        "优先直接复制音频流（不重编码）；不兼容时自动回退为 AAC 192k",
    ),
    "aac": ExtractFormat("aac", "AAC 192k", ".aac", "编码为通用 AAC 音频（192 kbps）"),
    "mp3": ExtractFormat("mp3", "MP3 192k", ".mp3", "编码为 MP3 音频（192 kbps）"),
    "ogg": ExtractFormat("ogg", "OGG 128k", ".ogg", "编码为 Ogg Vorbis 音频（128 kbps）"),
    "flac": ExtractFormat("flac", "FLAC 无损", ".flac", "编码为无损 FLAC 音频"),
}

_COPY_CODEC_EXTENSION = {
    "aac": ".aac",
    "mp3": ".mp3",
    "opus": ".opus",
    "vorbis": ".ogg",
    "flac": ".flac",
    "ac3": ".ac3",
    "eac3": ".eac3",
    "alac": ".m4a",
}


@dataclass(slots=True)
class ExtractOptions:
    """User-selected options for extracting audio from videos."""

    format_key: str = "copy"
    output_mode: str = "alongside"  # "alongside" | "output_dir"
    output_dir: Path | None = None
    overwrite: bool = False

    def validate(self) -> ExtractFormat:
        if self.format_key not in EXTRACT_FORMATS:
            raise ValueError(f"不支持的音频提取格式：{self.format_key}")
        if self.output_mode not in {"alongside", "output_dir"}:
            raise ValueError(f"不支持的输出位置模式：{self.output_mode}")
        if self.output_mode == "output_dir" and self.output_dir is None:
            raise ValueError("选择共用输出目录时必须指定输出路径")
        return EXTRACT_FORMATS[self.format_key]


ExtractProgress = Callable[[Optional[float], float, float, float], None]


def collect_extractable_videos(
    target: Path,
    recursive: bool = False,
    excluded_dir: Path | None = None,
) -> list[Path]:
    """Discover video files eligible for audio extraction."""
    return collect_videos(target, recursive, excluded_dir)


def probe_extract_source(video_path: Path) -> tuple[VideoInfo, str | None]:
    """Probe video metadata and the primary audio stream codec."""
    media = probe_media(video_path)
    raw = ffprobe_json(video_path)
    audio_codec: str | None = None
    if raw:
        streams = get_audio_streams(raw)
        if streams:
            codec = streams[0].get("codec_name")
            if isinstance(codec, str) and codec:
                audio_codec = codec.lower()
    return media, audio_codec


def resolve_copy_extension(audio_codec: str | None) -> str:
    """Pick a compatible container extension for direct audio stream copy."""
    if not audio_codec:
        return ".aac"
    return _COPY_CODEC_EXTENSION.get(audio_codec.lower(), ".aac")


def build_extract_command(
    source: Path,
    output: Path,
    format_key: str,
    *,
    force_reencode_aac: bool = False,
) -> list[str]:
    """Build the FFmpeg command for stream-copy or transcoded audio extraction."""
    command = [
        "ffmpeg",
        "-y",
        "-hide_banner",
        "-nostats",
        "-progress",
        "pipe:1",
        "-i",
        str(source),
        "-vn",
    ]
    if format_key == "copy" and not force_reencode_aac:
        command += ["-acodec", "copy"]
    elif format_key in {"copy", "aac"}:
        command += ["-acodec", "aac", "-b:a", "192k"]
    elif format_key == "mp3":
        command += ["-acodec", "libmp3lame", "-b:a", "192k"]
    elif format_key == "ogg":
        command += ["-acodec", "libvorbis", "-b:a", "128k"]
    elif format_key == "flac":
        command += ["-acodec", "flac"]
    else:
        raise ValueError(f"不支持的音频提取格式：{format_key}")
    command.append(str(output))
    return command


def _reserve_output_path(
    dest_dir: Path,
    source_stem: str,
    extension: str,
    temporary: Path,
    overwrite: bool,
) -> Path:
    if overwrite:
        stem = _bounded_output_stem(source_stem, "", extension)
        target = dest_dir / f"{stem}{extension}"
        temporary.replace(target)
        return target
    for index in range(10001):
        suffix = "" if index == 0 else f"_{index}"
        stem = _bounded_output_stem(source_stem, suffix, extension)
        target = dest_dir / f"{stem}{suffix}{extension}"
        try:
            _publish_unoccupied(temporary, target)
            return target
        except FileExistsError:
            continue
    raise FileExistsError("目标目录中同名音频文件过多，无法分配输出路径")


def extract_audio_from_video(
    video_path: Path,
    options: ExtractOptions,
    *,
    duration_seconds: float | None = None,
    audio_codec: str | None = None,
    progress: ExtractProgress | None = None,
    control: ProcessControl | None = None,
) -> dict:
    """Extract audio from a single video file with safe temp staging and AAC fallback."""
    fmt = options.validate()
    if not video_path.is_file() or video_path.suffix.lower() not in VIDEO_EXTENSIONS:
        raise ValueError(f"源视频不存在或不受支持：{video_path}")
    for program in ("ffmpeg", "ffprobe"):
        if shutil.which(program) is None:
            raise RuntimeError(f"未找到 {program}，请先安装 FFmpeg 并加入 PATH")
    if control and control.cancel_requested.is_set():
        raise UserCancelled("任务已停止")

    input_size = video_path.stat().st_size
    dest_dir = video_path.parent if options.output_mode == "alongside" else options.output_dir
    assert dest_dir is not None
    dest_dir.mkdir(parents=True, exist_ok=True)

    target_ext = resolve_copy_extension(audio_codec) if options.format_key == "copy" else fmt.extension
    safe_stem = video_path.stem.encode("utf-8", errors="surrogateescape")[:140].decode(
        "utf-8", errors="ignore"
    ) or "audio"

    def _run_once(extension: str, *, force_reencode_aac: bool) -> tuple[Path, str] | None:
        fd, temp_name = tempfile.mkstemp(
            prefix=f".{safe_stem}_extract-",
            suffix=extension,
            dir=dest_dir,
        )
        os.close(fd)
        temporary = Path(temp_name)
        try:
            command = build_extract_command(
                video_path,
                temporary,
                options.format_key,
                force_reencode_aac=force_reencode_aac,
            )
            result = run_ffmpeg_with_progress(command, duration_seconds, progress, control)
            if result.returncode != 0:
                return None
            if not temporary.exists() or temporary.stat().st_size <= 0:
                return None
            verified = probe_audio(temporary)
            if not verified.codec:
                return None
            if control and control.cancel_requested.is_set():
                raise UserCancelled("任务已停止")
            target = _reserve_output_path(
                dest_dir, video_path.stem, extension, temporary, options.overwrite
            )
            return target, ("reencode" if force_reencode_aac or options.format_key != "copy" else "copy")
        finally:
            temporary.unlink(missing_ok=True)

    outcome = _run_once(target_ext, force_reencode_aac=False)
    if outcome is None and options.format_key == "copy":
        LOG.info("Direct audio copy failed for %s; falling back to AAC 192k", video_path.name)
        outcome = _run_once(".aac", force_reencode_aac=True)

    if outcome is None:
        return {
            "status": "error",
            "input": video_path,
            "output": None,
            "mode_used": None,
            "input_size": input_size,
            "output_size": 0,
            "message": "提取音频失败（可能不含音频流或编码器不支持）",
        }

    target, mode_used = outcome
    output_size = target.stat().st_size
    mode_label = "无损直出" if mode_used == "copy" else "转码输出"
    return {
        "status": "success",
        "input": video_path,
        "output": target,
        "mode_used": mode_used,
        "input_size": input_size,
        "output_size": output_size,
        "message": f"{mode_label}：{target.name}",
    }


def remove_source_videos(
    video_paths: list[Path],
    *,
    recycle: bool = True,
    logger: logging.Logger | None = None,
) -> tuple[int, int, list[str]]:
    """Delete source video files (sending to recycle bin by default)."""
    log = logger or LOG
    deleted = 0
    failed = 0
    errors: list[str] = []
    for path in video_paths:
        try:
            if not path.exists():
                continue
            if recycle:
                send2trash(str(path))
            else:
                os.unlink(path)
            deleted += 1
            log.info("Removed source video (%s): %s", "recycle" if recycle else "unlink", path)
        except Exception as exc:
            failed += 1
            errors.append(f"{path.name}: {exc}")
            log.warning("Failed to remove source video %s: %s", path, exc)
    return deleted, failed, errors
