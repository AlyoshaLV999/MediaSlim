"""Audio probing, validated encoding options, and safe single-file conversion."""

import errno
import json
import logging
import math
import os
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from collections.abc import Iterator
from typing import Callable

from .core import UserCancelled
from .process import ProcessControl, run_ffmpeg_with_progress


LOG = logging.getLogger(__name__)
AUDIO_EXTENSIONS = frozenset({
    ".aac", ".aif", ".aiff", ".flac", ".m4a", ".mp3", ".oga",
    ".ogg", ".opus", ".wav", ".wma",
})


@dataclass(frozen=True)
class AudioFormat:
    """Output container and encoder; lossless formats do not accept a bitrate."""

    label: str
    extension: str
    encoder: str
    muxer: str
    lossy: bool


AUDIO_FORMATS: dict[str, AudioFormat] = {
    "mp3": AudioFormat("MP3", ".mp3", "libmp3lame", "mp3", True),
    "opus": AudioFormat("Opus", ".opus", "libopus", "opus", True),
    "ogg": AudioFormat("Ogg Vorbis", ".ogg", "libvorbis", "ogg", True),
    "aac": AudioFormat("AAC · M4A", ".m4a", "aac", "ipod", True),
    "flac": AudioFormat("FLAC · 无损", ".flac", "flac", "flac", False),
    "wav": AudioFormat("WAV · PCM", ".wav", "pcm_s16le", "wav", False),
}
SAMPLE_RATES = (8000, 12000, 16000, 22050, 24000, 32000, 44100, 48000)
LOSSY_BITRATES_KBPS = (64, 96, 128, 160, 192, 256, 320)
FORMAT_SAMPLE_RATES: dict[str, tuple[int, ...]] = {
    "opus": (48000,),
    "ogg": (44100, 48000),
}
FORMAT_BITRATES_KBPS: dict[str, tuple[int, ...]] = {
    "opus": (64, 96, 128, 160, 192, 256),
    "ogg": (64, 96, 128, 160, 192),
}


@dataclass(frozen=True)
class AudioInfo:
    """Best-effort source metadata; unavailable fields stay empty."""

    size_bytes: int | None = None
    codec: str | None = None
    sample_rate: int | None = None
    bitrate_bps: int | None = None
    bitrate_is_total: bool = False
    channels: int | None = None
    duration_seconds: float | None = None


@dataclass(frozen=True)
class AudioOptions:
    """Immutable controls captured when the audio file joins the queue."""

    format_key: str
    sample_rate: int | None
    bitrate_kbps: int | None
    output_dir: Path

    def validate(self) -> AudioFormat:
        """Reject unsupported combinations before starting any background work."""
        if self.format_key not in AUDIO_FORMATS:
            raise ValueError("不支持的音频输出格式")
        fmt = AUDIO_FORMATS[self.format_key]
        if self.sample_rate is not None and self.sample_rate not in SAMPLE_RATES:
            raise ValueError("采样频率不在支持范围内")
        allowed_samples = FORMAT_SAMPLE_RATES.get(self.format_key, SAMPLE_RATES)
        if self.sample_rate is not None and self.sample_rate not in allowed_samples:
            raise ValueError("所选格式不支持该采样频率")
        if fmt.lossy and self.bitrate_kbps not in FORMAT_BITRATES_KBPS.get(
            self.format_key, LOSSY_BITRATES_KBPS
        ):
            raise ValueError("请选择有效的音频码率")
        if not fmt.lossy and self.bitrate_kbps is not None:
            raise ValueError("无损格式不能设置目标码率")
        if not str(self.output_dir):
            raise ValueError("输出目录不能为空")
        return fmt


def _positive_number(value: object) -> float | None:
    try:
        number = float(value)
    except (ValueError, TypeError, OverflowError):
        return None
    return number if math.isfinite(number) and number > 0 else None


def probe_audio(path: Path, timeout: float = 10) -> AudioInfo:
    """Read the first audio stream, bounding FFprobe time and accepting partial data."""
    try:
        size = path.stat().st_size
    except OSError as error:
        LOG.warning("Cannot stat audio %s: %s", path, error)
        size = None
    try:
        result = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "a:0",
             "-show_entries", "stream=codec_name,sample_rate,bit_rate,channels:format=duration,bit_rate",
             "-of", "json", str(path)],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=timeout, check=False,
        )
        if result.returncode != 0:
            LOG.warning("FFprobe failed for audio %s: %s", path, result.stderr[-300:])
            return AudioInfo(size_bytes=size)
        payload = json.loads(result.stdout)
    except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError) as error:
        LOG.warning("Cannot probe audio %s: %s", path, error)
        return AudioInfo(size_bytes=size)
    if not isinstance(payload, dict):
        return AudioInfo(size_bytes=size)
    streams = payload.get("streams")
    stream = streams[0] if isinstance(streams, list) and streams and isinstance(streams[0], dict) else {}
    container = payload.get("format")
    container = container if isinstance(container, dict) else {}
    stream_rate = _positive_number(stream.get("bit_rate"))
    total_rate = _positive_number(container.get("bit_rate"))
    rate = stream_rate or total_rate
    sample = _positive_number(stream.get("sample_rate"))
    channels = _positive_number(stream.get("channels"))
    return AudioInfo(
        size_bytes=size,
        codec=str(stream["codec_name"]) if stream.get("codec_name") else None,
        sample_rate=int(sample) if sample else None,
        bitrate_bps=int(rate) if rate else None,
        bitrate_is_total=stream_rate is None and total_rate is not None,
        channels=int(channels) if channels else None,
        duration_seconds=_positive_number(container.get("duration")),
    )


def collect_audio(path: Path, recursive: bool, output_dir: Path) -> Iterator[Path]:
    """Yield audio paths incrementally without following directory links."""
    if path.is_file():
        if path.suffix.lower() in AUDIO_EXTENSIONS:
            yield path
        return
    if not path.is_dir():
        return
    output = output_dir.resolve()
    for root, directories, files in os.walk(path, followlinks=False):
        folder = Path(root)
        directories[:] = [name for name in directories if not (folder / name).is_symlink()
                          and (folder / name).resolve() != output
                          and output not in (folder / name).resolve().parents]
        for name in files:
            item = folder / name
            if item.suffix.lower() in AUDIO_EXTENSIONS and item.is_file():
                yield item
        if not recursive:
            break


def _publish_audio(temporary: Path, target: Path) -> None:
    """Publish without replacing a file; copy when the filesystem forbids links."""
    try:
        os.link(temporary, target)
        return
    except OSError as error:
        if error.errno not in {errno.EPERM, errno.EOPNOTSUPP, errno.ENOSYS, errno.EXDEV}:
            raise
    identity: os.stat_result | None = None
    complete = False
    try:
        with target.open("xb") as destination:
            identity = os.fstat(destination.fileno())
            with temporary.open("rb") as source:
                shutil.copyfileobj(source, destination, length=1024 * 1024)
        complete = True
    finally:
        if not complete and identity is not None:
            try:
                current = target.stat()
                if (current.st_dev, current.st_ino) == (identity.st_dev, identity.st_ino):
                    target.unlink()
            except OSError:
                LOG.warning("Cannot remove incomplete audio output %s", target, exc_info=True)


AudioProgress = Callable[[float | None, float, float, float], None]


def transcode_audio(source: Path, options: AudioOptions, info: AudioInfo,
                    progress: AudioProgress | None = None,
                    control: ProcessControl | None = None) -> Path:
    """Encode to a private temporary file, validate it, then publish without overwrite.

    On failure or cancellation, only the temporary file created by this call is removed.
    Existing files and the original source are never modified.
    """
    fmt = options.validate()
    if not source.is_file() or source.suffix.lower() not in AUDIO_EXTENSIONS:
        raise ValueError("音频源文件不存在或格式不受支持")
    for program in ("ffmpeg", "ffprobe"):
        if shutil.which(program) is None:
            raise RuntimeError(f"未找到 {program}，请将其加入系统 PATH")
    if control and control.cancel_requested.is_set():
        raise UserCancelled("任务已停止")
    options.output_dir.mkdir(parents=True, exist_ok=True)
    # Leave room for the private suffix and numbered output on filesystems with
    # a 255-byte component limit, including names with multibyte characters.
    safe_stem = source.stem.encode("utf-8", errors="surrogateescape")[:160].decode(
        "utf-8", errors="ignore"
    ) or "audio"
    fd, private_name = tempfile.mkstemp(
        prefix=f".{safe_stem}_audio-", suffix=fmt.extension, dir=options.output_dir,
    )
    os.close(fd)
    temporary = Path(private_name)
    try:
        command = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
                   "-i", str(source), "-map", "0:a:0", "-vn", "-sn", "-dn",
                   "-c:a", fmt.encoder]
        if options.sample_rate is not None:
            command += ["-ar", str(options.sample_rate)]
        elif options.format_key == "ogg" and info.sample_rate not in FORMAT_SAMPLE_RATES["ogg"]:
            # libvorbis cannot always open low-rate streams at the requested
            # bitrate; auto mode adapts the source before encoding.
            command += ["-ar", "48000"]
        if fmt.lossy:
            command += ["-b:a", f"{options.bitrate_kbps}k"]
        command += ["-progress", "pipe:1", "-f", fmt.muxer, str(temporary)]
        result = run_ffmpeg_with_progress(command, info.duration_seconds, progress, control)
        if result.returncode:
            raise RuntimeError(f"音频转码失败：{result.stderr[-600:] or 'FFmpeg 未能完成编码'}")
        verified = probe_audio(temporary)
        if not verified.codec or not verified.size_bytes or verified.size_bytes <= 0:
            raise RuntimeError("输出音频校验失败，未发布文件")
        if control and control.cancel_requested.is_set():
            raise UserCancelled("任务已停止")
        for index in range(1, 10001):
            suffix = "" if index == 1 else f"_{index}"
            target = options.output_dir / f"{safe_stem}_audio{suffix}{fmt.extension}"
            try:
                _publish_audio(temporary, target)
                return target
            except FileExistsError:
                continue
        raise FileExistsError("输出目录中同名文件过多，无法分配输出路径")
    finally:
        temporary.unlink(missing_ok=True)
