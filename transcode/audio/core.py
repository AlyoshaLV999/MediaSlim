"""Audio probing, validated encoding options, and safe single-file conversion."""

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

from transcode.video.archive import _publish_unoccupied as _publish_audio
from transcode.video.core import UserCancelled
from transcode.video.process import ProcessControl, run_ffmpeg_with_progress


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
# Common button values. Numeric custom values are accepted where the encoder allows them.
SAMPLE_RATES = (8000, 16000, 22050, 32000, 44100, 48000, 96000)
LOSSY_BITRATES_KBPS = (32, 64, 96, 128, 192, 256, 320, 512)
MIN_SAMPLE_RATE = 8000
MAX_SAMPLE_RATE = 96000
FORMAT_SAMPLE_RATES: dict[str, tuple[int, ...]] = {
    "mp3": (8000, 11025, 12000, 16000, 22050, 24000, 32000, 44100, 48000),
    "opus": (48000,),
    "ogg": (44100, 48000),
    "aac": (8000, 11025, 12000, 16000, 22050, 24000, 32000, 44100,
            48000, 64000, 88200, 96000),
}
FORMAT_BITRATES_KBPS: dict[str, tuple[int, ...]] = {
    "mp3": (32, 64, 96, 128, 192, 256, 320),
    "opus": (32, 64, 96, 128, 192, 256),
    "ogg": (64, 96, 128, 192),
}
FORMAT_BITRATE_BOUNDS: dict[str, tuple[int, int]] = {
    "mp3": (32, 320), "opus": (16, 256), "ogg": (64, 192), "aac": (32, 512),
}


def audio_bitrate_bounds(format_key: str) -> tuple[int, int]:
    """Give the usable numeric bitrate interval for the selected format."""
    return FORMAT_BITRATE_BOUNDS[format_key]


def audio_rate_error(format_key: str, sample_rate: int | None,
                     bitrate_kbps: int | None) -> str | None:
    """Return the first unsupported sample/bitrate combination, if any.

    The numeric range is broader than the visible presets; fixed-rate codecs
    still require supported clock rates. Vorbis and Opus use conservative
    bitrate limits that also work for mono input.
    """
    if format_key not in AUDIO_FORMATS:
        return "不支持的音频输出格式"
    if sample_rate is not None:
        if isinstance(sample_rate, bool) or not isinstance(sample_rate, int) or not (
            MIN_SAMPLE_RATE <= sample_rate <= MAX_SAMPLE_RATE
        ):
            return "采样频率必须是 8–96 kHz 范围内的数字"
        allowed = FORMAT_SAMPLE_RATES.get(format_key)
        if allowed is not None and sample_rate not in allowed:
            return f"{AUDIO_FORMATS[format_key].label} 不支持 {sample_rate / 1000:g} kHz 采样频率"
    if not AUDIO_FORMATS[format_key].lossy:
        return "无损格式不能设置目标码率" if bitrate_kbps is not None else None
    bounds = audio_bitrate_bounds(format_key)
    if isinstance(bitrate_kbps, bool) or not isinstance(bitrate_kbps, int) or not (
        bounds[0] <= bitrate_kbps <= bounds[1]
    ):
        return f"{AUDIO_FORMATS[format_key].label} 码率应为 {bounds[0]}–{bounds[1]} kbps"
    return None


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
    """Immutable options bound to an audio worker when conversion begins."""

    format_key: str
    sample_rate: int | None
    bitrate_kbps: int | None
    output_dir: Path

    def validate(self) -> AudioFormat:
        """Reject unsupported combinations before starting any background work."""
        if self.format_key not in AUDIO_FORMATS:
            raise ValueError("不支持的音频输出格式")
        fmt = AUDIO_FORMATS[self.format_key]
        error = audio_rate_error(self.format_key, self.sample_rate, self.bitrate_kbps)
        if error:
            raise ValueError(error)
        if not str(self.output_dir):
            raise ValueError("输出目录不能为空")
        return fmt


def effective_audio_bitrate_bps(options: AudioOptions, info: AudioInfo) -> int | None:
    """Cap a lossy target at the measured source rate within encoder limits.

    Unknown source rates retain the requested target. A format's supported
    minimum takes precedence when the source rate is below that minimum.
    """
    if not options.validate().lossy:
        return None
    minimum, maximum = audio_bitrate_bounds(options.format_key)
    target = options.bitrate_kbps
    if target is None:
        raise ValueError("有损音频格式需要目标码率")
    requested = target * 1000
    source = info.bitrate_bps
    if isinstance(source, int) and not isinstance(source, bool) and source > 0:
        requested = min(requested, source)
    return max(minimum * 1000, min(maximum * 1000, requested))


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


def _source_identity(info: os.stat_result) -> tuple[int, int, int, int]:
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def _bounded_output_stem(stem: str, disambiguator: str, extension: str) -> str:
    """Keep the source basename when possible while respecting filesystem limits."""
    fixed = f"{disambiguator}{extension}"
    if os.name == "nt":
        remaining = 255 - len(fixed.encode("utf-16-le", errors="surrogatepass")) // 2
        parts: list[str] = []
        used = 0
        for character in stem:
            width = len(character.encode("utf-16-le", errors="surrogatepass")) // 2
            if used + width > remaining:
                break
            parts.append(character)
            used += width
        return "".join(parts) or "audio"
    remaining = 255 - len(os.fsencode(fixed))
    parts: list[str] = []
    used = 0
    for character in stem:
        width = len(os.fsencode(character))
        if used + width > remaining:
            break
        parts.append(character)
        used += width
    return "".join(parts) or "audio"


def archive_audio_output(source: Path, output: Path,
                         source_before: os.stat_result,
                         kind: str = "音频") -> tuple[str, Path | None, str]:
    """Keep only the smaller validated audio; never publish under the wrong suffix.

    A changed source aborts archiving and leaves the encoded output available.
    A different container is installed under an unused, correctly suffixed name
    before the original is removed. Errors propagate with the output retained.
    """
    if source == output:
        raise ValueError("源文件与输出文件路径相同，拒绝归档")
    if _source_identity(source.stat()) != _source_identity(source_before):
        raise RuntimeError("源文件在转码过程中发生变化，转码结果已保留，未归档")
    output_size = output.stat().st_size
    source_size = source_before.st_size
    if output_size >= source_size:
        output.unlink()
        return "已跳过", None, "转码结果未小于源文件，已删除转码结果并保留源文件"

    if source.suffix.lower() == output.suffix.lower():
        descriptor, stage_name = tempfile.mkstemp(
            prefix=f".{source.stem[:40]}-archive-", suffix=source.suffix,
            dir=source.parent,
        )
        os.close(descriptor)
        staged = Path(stage_name)
        try:
            shutil.copyfile(output, staged)
            if _source_identity(source.stat()) != _source_identity(source_before):
                raise RuntimeError("源文件在归档时发生变化，未覆盖源文件")
            staged.replace(source)
        finally:
            staged.unlink(missing_ok=True)
        target = source
    else:
        # Reserve the destination without replacing an unrelated file.
        for index in range(10001):
            suffix = "" if index == 0 else f"_transcoded{index if index > 1 else ''}"
            target = source.with_name(f"{source.stem}{suffix}{output.suffix}")
            try:
                _publish_audio(output, target)
                break
            except FileExistsError:
                continue
        else:
            raise FileExistsError("源目录中同名文件过多，无法归档")
        try:
            if _source_identity(source.stat()) != _source_identity(source_before):
                raise RuntimeError("源文件在归档时发生变化，未删除源文件")
            source.unlink()
        except (OSError, RuntimeError):
            try:
                target.unlink()
            except OSError:
                LOG.warning("Cannot remove failed audio archive %s", target, exc_info=True)
            raise

    try:
        output.unlink()
    except OSError as error:
        LOG.warning("Cannot remove redundant audio output %s: %s", output, error)
        return "已归档", target, f"较小结果已归档到 {target}；多余的输出文件删除失败：{error}"
    return "已归档", target, f"转码结果更小，已由 {target.name} 替换源{kind}"


AudioProgress = Callable[[float | None, float, float, float], None]


def transcode_audio(source: Path, options: AudioOptions, info: AudioInfo,
                    progress: AudioProgress | None = None,
                    control: ProcessControl | None = None,
                    checkpoint_id: str | None = None) -> Path:
    """Encode to a private temporary file, validate it, then publish without overwrite.

    On failure or cancellation, only the active temporary file is removed. When
    checkpoint_id is provided, completed segments survive for a later retry.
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
    if checkpoint_id is not None:
        return _transcode_audio_resumable(source, options, info, progress,
                                          control, checkpoint_id)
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
        command = _audio_command(source, options, info, temporary, fmt.muxer)
        result = run_ffmpeg_with_progress(command, info.duration_seconds, progress, control)
        if result.returncode:
            raise RuntimeError(f"音频转码失败：{result.stderr[-600:] or 'FFmpeg 未能完成编码'}")
        verified = probe_audio(temporary)
        if not verified.codec or not verified.size_bytes or verified.size_bytes <= 0:
            raise RuntimeError("输出音频校验失败，未发布文件")
        if control and control.cancel_requested.is_set():
            raise UserCancelled("任务已停止")
        for index in range(10001):
            suffix = "" if index == 0 else f"_{index}"
            output_stem = _bounded_output_stem(source.stem, suffix, fmt.extension)
            target = options.output_dir / f"{output_stem}{suffix}{fmt.extension}"
            try:
                _publish_audio(temporary, target)
                return target
            except FileExistsError:
                continue
        raise FileExistsError("输出目录中同名文件过多，无法分配输出路径")
    finally:
        temporary.unlink(missing_ok=True)


def _audio_command(source: Path, options: AudioOptions, info: AudioInfo,
                   output: Path, muxer: str,
                   start: float | None = None, length: float | None = None,
                   *, accurate_seek: bool = False,
                   concat_input: bool = False,
                   lossless_segment: bool = False) -> list[str]:
    fmt = options.validate()
    command = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-y"]
    if start is not None and length is not None and not accurate_seek:
        command += ["-ss", f"{start:.6f}"]
    if concat_input:
        command += ["-f", "concat", "-safe", "1"]
    command += ["-i", str(source)]
    if start is not None and length is not None and accurate_seek:
        command += ["-ss", f"{start:.6f}"]
    if length is not None:
        command += ["-t", f"{length:.6f}"]
    command += ["-map", "0:a:0", "-vn", "-sn", "-dn",
                "-c:a", "flac" if lossless_segment else fmt.encoder]
    if options.sample_rate is not None:
        command += ["-ar", str(options.sample_rate)]
    elif options.format_key == "ogg" and info.sample_rate not in FORMAT_SAMPLE_RATES["ogg"]:
        command += ["-ar", "48000"]
    if fmt.lossy and not lossless_segment:
        command += ["-b:a", str(effective_audio_bitrate_bps(options, info))]
    return command + ["-progress", "pipe:1", "-f", muxer, str(output)]


def _transcode_audio_resumable(source: Path, options: AudioOptions, info: AudioInfo,
                               progress: AudioProgress | None, control: ProcessControl | None,
                               identifier: str) -> Path:
    """Resume committed chunks and publish only after complete audio verification."""
    from transcode.video.resume import checkpoint_directory, indexed_aac_source, run_segmented

    fmt = options.validate()
    source_stat = source.stat()
    identity = [source_stat.st_dev, source_stat.st_ino,
                source_stat.st_size, source_stat.st_mtime_ns]
    encoding_source = source
    if source.suffix.lower() == ".aac":
        encoding_source = indexed_aac_source(source, identifier, control)
    current_duration = probe_audio(encoding_source).duration_seconds
    if encoding_source != source and not current_duration:
        raise RuntimeError("无法从 AAC 索引读取准确时长；原检查点已保留")
    duration = current_duration or (
        info.duration_seconds if info.size_bytes == source_stat.st_size else 0
    )
    directory = checkpoint_directory("audio", identifier)
    joined = directory / f"joined{fmt.extension}"
    fingerprint = {"format_key": options.format_key, "sample_rate": options.sample_rate,
                   "bitrate_kbps": options.bitrate_kbps, "source_identity": identity}
    effective_bitrate = effective_audio_bitrate_bps(options, info)
    if effective_bitrate is not None and effective_bitrate != options.bitrate_kbps * 1000:
        # Older checkpoints used the requested rate. Rebuild their chunks when
        # the source-rate cap changes the actual encoder settings.
        fingerprint["effective_bitrate_bps"] = effective_bitrate
    if encoding_source != source:
        fingerprint["seek_source"] = "indexed_aac"
    lossless_segments = options.format_key in {"mp3", "aac"}
    if lossless_segments:
        # Encoder priming/padding is repeated for every independently encoded
        # MP3/AAC chunk. Encode them once, after assembling lossless chunks.
        fingerprint["segment_codec"] = "flac"

    def segment_command(start: float, length: float, destination: Path) -> list[str]:
        return _audio_command(encoding_source, options, info, destination,
                              "matroska", start, length,
                              lossless_segment=lossless_segments)

    def valid_segment(path: Path, length: float) -> bool:
        measured = probe_audio(path).duration_seconds
        return measured is not None and measured > 0 and abs(measured - length) <= 0.25

    def accurate_segment(start: float, length: float, destination: Path) -> list[str]:
        return _audio_command(encoding_source, options, info, destination,
                              "matroska", start, length, accurate_seek=True,
                              lossless_segment=lossless_segments)

    def final_command(listing: Path, destination: Path) -> list[str]:
        return _audio_command(listing, options, info, destination, fmt.muxer,
                              concat_input=True)

    run_segmented("audio", identifier, source, fingerprint, duration,
                  segment_command, joined, progress, control,
                  verify_segment=valid_segment, fallback_command=accurate_segment,
                  audio_final_command=final_command if lossless_segments else None)
    verified = probe_audio(joined)
    if (not verified.codec or not verified.size_bytes or verified.size_bytes <= 0
            or not verified.duration_seconds or abs(verified.duration_seconds - duration) > 1):
        raise RuntimeError(
            f"合并音频校验失败（源时长 {duration:.3f} 秒，"
            f"结果时长 {verified.duration_seconds or 0:.3f} 秒）；已保留检查点供重试"
        )
    if control and control.cancel_requested.is_set():
        raise UserCancelled("任务已停止，已完成的分段已保留")
    for index in range(10001):
        suffix = "" if index == 0 else f"_{index}"
        stem = _bounded_output_stem(source.stem, suffix, fmt.extension)
        target = options.output_dir / f"{stem}{suffix}{fmt.extension}"
        try:
            _publish_audio(joined, target)
            return target
        except FileExistsError:
            continue
    raise FileExistsError("输出目录中同名文件过多，无法分配输出路径")
