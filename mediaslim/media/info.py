"""Bounded FFprobe metadata reads for queue badges and comparisons."""

import json
import logging
import math
import subprocess
from dataclasses import dataclass
from pathlib import Path

from mediaslim.video.core import parse_fps


LOG = logging.getLogger(__name__)


@dataclass(frozen=True)
class VideoInfo:
    """Optional source metadata; missing probe fields never block queue import."""

    size_bytes: int | None = None
    codec: str | None = None
    fps: float | None = None
    bitrate_bps: int | None = None
    bitrate_is_total: bool = False
    width: int | None = None
    height: int | None = None
    duration_seconds: float | None = None


def _positive_float(value: object) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) and number > 0 else None


def _positive_int(value: object) -> int | None:
    try:
        number = int(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if number > 0 else None


def probe_media(path: Path, timeout: float = 10) -> VideoInfo:
    """Probe one video's first video stream with a deadline and partial fallback."""
    try:
        size = path.stat().st_size
    except OSError as error:
        LOG.warning("Cannot stat media %s: %s", path, error)
        size = None
    try:
        result = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0",
             "-show_entries", "stream=codec_name,width,height,avg_frame_rate,bit_rate:format=duration,bit_rate",
             "-of", "json", str(path)],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=timeout, check=False,
        )
        if result.returncode != 0:
            LOG.warning("FFprobe failed for %s: %s", path, result.stderr.strip()[-300:])
            return VideoInfo(size_bytes=size)
        data = json.loads(result.stdout)
    except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError) as error:
        LOG.warning("Cannot probe media %s: %s", path, error)
        return VideoInfo(size_bytes=size)
    if not isinstance(data, dict):
        LOG.warning("Unexpected FFprobe data for %s", path)
        return VideoInfo(size_bytes=size)
    streams = data.get("streams")
    if not isinstance(streams, list):
        streams = []
    stream = streams[0] if streams and isinstance(streams[0], dict) else {}
    container = data.get("format") or {}
    if not isinstance(container, dict):
        container = {}
    video_rate = _positive_float(stream.get("bit_rate"))
    total_rate = _positive_float(container.get("bit_rate"))
    fps = parse_fps(str(stream.get("avg_frame_rate") or ""))
    return VideoInfo(
        size_bytes=size,
        codec=str(stream["codec_name"]) if stream.get("codec_name") else None,
        fps=fps if fps and math.isfinite(fps) and fps > 0 else None,
        bitrate_bps=int(video_rate or total_rate) if video_rate or total_rate else None,
        bitrate_is_total=video_rate is None and total_rate is not None,
        width=_positive_int(stream.get("width")),
        height=_positive_int(stream.get("height")),
        duration_seconds=_positive_float(container.get("duration")),
    )


def format_media_size(size_bytes: int | float) -> str:
    """Render source and projected byte counts with a useful unit at any size."""
    try:
        value = float(size_bytes)
    except (TypeError, ValueError, OverflowError):
        return "大小未知"
    if not math.isfinite(value) or value < 0:
        return "大小未知"
    if value == 0:
        return "0 B"
    unit = "B"
    for candidate in ("KB", "MB", "GB", "TB"):
        if value < 1024:
            break
        value /= 1024
        unit = candidate
    return f"{value:.0f} {unit}" if value >= 10 else f"{value:.1f} {unit}"


def media_badges(info: VideoInfo) -> list[tuple[str, str]]:
    """Return compact text and high-contrast background pairs for a queue row."""
    badges: list[tuple[str, str]] = []
    if info.size_bytes is not None:
        badges.append((format_media_size(info.size_bytes), "#dcecfb"))
    if info.fps:
        badges.append((f"{info.fps:g} fps", "#e3f4e7"))
    if info.bitrate_bps:
        prefix = "总 " if info.bitrate_is_total else ""
        badges.append((f"视频流码率 {prefix}{info.bitrate_bps / 1_000_000:.2g} Mbps", "#fff0d5"))
    if info.width and info.height:
        badges.append((f"{info.width}×{info.height}", "#f1e9fc"))
    if info.duration_seconds:
        seconds = round(info.duration_seconds)
        minutes, seconds = divmod(seconds, 60)
        hours, minutes = divmod(minutes, 60)
        duration = f"{hours:d}:{minutes:02d}:{seconds:02d}" if hours else f"{minutes:d}:{seconds:02d}"
        badges.append((f"{duration}", "#e9edf2"))
        if info.size_bytes:
            source_average_bitrate = info.size_bytes * 8 / info.duration_seconds
            badges.append((f"源平均码率 {source_average_bitrate / 1_000_000:.2g} Mbps", "#fff0d5"))
    if info.codec:
        badges.append((f"{info.codec.upper()}", "#e5f3f1"))
    return badges
