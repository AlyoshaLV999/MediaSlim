"""Durable, source-bound segment checkpoints for desktop audio and video tasks."""

from __future__ import annotations

import json
import logging
import math
import os
import re
import shutil
from collections.abc import Callable
from pathlib import Path

from mediaslim.video.core import UserCancelled
from mediaslim.video.process import ProcessControl, ProgressCallback, run_ffmpeg_with_progress
from mediaslim.config.settings import data_directory

LOG = logging.getLogger(__name__)
SEGMENT_SECONDS = 15
VIDEO_SEGMENT_TIMELINE_VERSION = "source_frame_pts_v1"
_IDENTIFIER = re.compile(r"[0-9a-f]{32}\Z")


def checkpoint_directory(kind: str, identifier: str) -> Path:
    """Locate a private checkpoint without accepting path components from saved data."""
    if kind not in {"audio", "video"} or not _IDENTIFIER.fullmatch(identifier):
        raise ValueError("无效的任务检查点标识")
    return data_directory() / "checkpoints" / kind / identifier


def discard_checkpoint(kind: str, identifier: str) -> None:
    """Remove private segments only after the corresponding queue entry is removed or saved complete."""
    try:
        shutil.rmtree(checkpoint_directory(kind, identifier))
    except FileNotFoundError:
        # Saving the queue is periodic; an already removed checkpoint is normal.
        pass


def checkpoint_progress(kind: str, identifier: str) -> int:
    """Return the last committed percentage for display, without trusting incomplete fragments."""
    position, duration = _checkpoint_position(kind, identifier)
    return min(99, int(position / duration * 100)) if duration else 0


def checkpoint_media_seconds(kind: str, identifier: str) -> float:
    """Return committed media position, excluding incompatible legacy audio chunks."""
    return _checkpoint_position(kind, identifier)[0]


def _checkpoint_position(kind: str, identifier: str) -> tuple[float, float]:
    """Read the verified committed position and duration in one manifest pass."""
    try:
        manifest = json.loads((checkpoint_directory(kind, identifier) / "state.json").read_text(encoding="utf-8"))
        saved_options = manifest.get("options")
        if (kind == "audio" and str(manifest.get("source", "")).lower().endswith(".aac")
                and isinstance(saved_options, dict)
                and saved_options.get("seek_source") != "indexed_aac"):
            return 0.0, 0.0  # Legacy raw-AAC segments must be rebuilt with accurate seeking.
        if (kind == "audio" and isinstance(saved_options, dict)
                and saved_options.get("format_key") in {"mp3", "aac"}
                and saved_options.get("segment_codec") != "flac"):
            return 0.0, 0.0  # Legacy encoded chunks accumulate encoder padding.
        if (kind == "video" and isinstance(saved_options, dict)
                and saved_options.get("segment_timeline") != VIDEO_SEGMENT_TIMELINE_VERSION):
            return 0.0, 0.0  # Old chunks used per-stream timestamps that could shift at joins.
        count = manifest["completed"]
        duration = manifest["duration"]
        if (isinstance(count, int) and not isinstance(count, bool) and count >= 0
                and isinstance(duration, (int, float)) and math.isfinite(duration) and duration > 0
                and count <= math.ceil(duration / SEGMENT_SECONDS)):
            return min(count * SEGMENT_SECONDS, duration), duration
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return 0.0, 0.0


def _atomic_json(path: Path, value: dict) -> None:
    temporary = path.with_suffix(".tmp")
    try:
        with temporary.open("w", encoding="utf-8") as stream:
            json.dump(value, stream, ensure_ascii=False)
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def _identity(source: Path) -> list[int]:
    stat = source.stat()
    return [stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns]


def indexed_aac_source(source: Path, identifier: str,
                       control: ProcessControl | None) -> Path:
    """Stream-copy raw AAC into a seekable private container bound to the source.

    ADTS duration and byte-offset seeking are bitrate estimates for VBR files.
    Matroska's cue index gives each later segment an accurate input position.
    """
    directory = checkpoint_directory("audio", identifier)
    directory.mkdir(parents=True, exist_ok=True)
    identity = _identity(source)
    manifest_path = directory / "state.json"
    if manifest_path.exists():
        try:
            saved = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as error:
            raise ValueError("检查点损坏；请从队列移除该任务后重新添加") from error
        if (not isinstance(saved, dict) or saved.get("source") != str(source.resolve())
                or saved.get("identity") != identity):
            raise ValueError("源文件已变化；请从队列移除该任务后重新添加")
    indexed = directory / "source-index.mka"
    stamp = directory / "source-index.json"
    if indexed.is_file() and indexed.stat().st_size and stamp.is_file():
        try:
            record = json.loads(stamp.read_text(encoding="utf-8"))
            if record == {"source": str(source.resolve()), "identity": identity}:
                return indexed
        except (OSError, ValueError):
            pass
    partial = directory / "source-index.partial.mka"
    partial.unlink(missing_ok=True)
    try:
        command = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
                   "-i", str(source), "-map", "0:a:0", "-c:a", "copy",
                   "-f", "matroska", str(partial)]
        result = run_ffmpeg_with_progress(command, None, lambda *_: None, control)
        if result.returncode or not partial.is_file() or not partial.stat().st_size:
            raise RuntimeError(f"无法为 AAC 建立准确索引：{result.stderr[-600:]}")
        if _identity(source) != identity:
            raise RuntimeError("建立索引时源文件发生变化；已保留原检查点")
        partial.replace(indexed)
        _atomic_json(stamp, {"source": str(source.resolve()), "identity": identity})
        LOG.info("Created seek index for AAC task %s", identifier)
        return indexed
    finally:
        partial.unlink(missing_ok=True)


def _manifest(kind: str, identifier: str, source: Path, options: dict,
              duration: float) -> tuple[Path, int]:
    if not math.isfinite(duration) or duration <= 0:
        raise ValueError("无法获取有效媒体时长，不能建立可恢复的转换检查点")
    directory = checkpoint_directory(kind, identifier)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "state.json"
    expected = {"version": 1, "source": str(source.resolve()),
                "identity": _identity(source), "options": options, "duration": duration}
    if path.exists():
        try:
            saved = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as error:
            raise ValueError("检查点损坏；请从队列移除该任务后重新添加") from error
        if not isinstance(saved, dict):
            raise ValueError("检查点格式无效；请从队列移除该任务后重新添加")
        if any(saved.get(key) != value for key, value in expected.items()):
            old_options = saved.get("options")
            missing_keys = set(options) - set(old_options) if isinstance(old_options, dict) else set()
            can_rebuild_audio = (
                kind == "audio" and isinstance(old_options, dict)
                and {"format_key", "sample_rate", "bitrate_kbps", "source_identity"} <= old_options.keys()
                and bool(missing_keys) and missing_keys <= {
                    "seek_source", "segment_codec", "effective_bitrate_bps"
                }
                and ("seek_source" not in missing_keys or options.get("seek_source") == "indexed_aac")
                and ("segment_codec" not in missing_keys or options.get("segment_codec") == "flac")
                and old_options == {key: value for key, value in options.items() if key in old_options}
                and saved.get("version") == 1 and saved.get("source") == expected["source"]
                and saved.get("identity") == expected["identity"]
            )
            can_rebuild_video = (
                kind == "video" and isinstance(old_options, dict)
                and bool(missing_keys)
                and missing_keys <= {"segment_timeline", "container"}
                and options.get("segment_timeline") == VIDEO_SEGMENT_TIMELINE_VERSION
                and old_options == {key: value for key, value in options.items() if key in old_options}
                and saved.get("version") == 1 and saved.get("source") == expected["source"]
                and saved.get("identity") == expected["identity"]
            )
            if not (can_rebuild_audio or can_rebuild_video):
                raise ValueError("源文件或转换参数已变化；请从队列移除该任务后重新添加")
            # Old audio chunks may have seek/padding errors, and old video chunks
            # used a different timestamp origin. Rebuild them before joining.
            LOG.warning("Rebuilding incompatible %s checkpoint for task %s", kind, identifier)
            _atomic_json(path, {**expected, "completed": 0})
            saved = {**expected, "completed": 0}
        completed = saved.get("completed")
        if (not isinstance(completed, int) or isinstance(completed, bool)
                or not 0 <= completed <= math.ceil(duration / SEGMENT_SECONDS)):
            raise ValueError("检查点段数无效；请从队列移除该任务后重新添加")
    else:
        completed = 0
        _atomic_json(path, {**expected, "completed": 0})
    for index in range(completed):
        extension = ".mp4" if kind == "video" else ".mkv"
        segment = directory / f"{index:06d}{extension}"
        if not segment.is_file() or segment.stat().st_size == 0:
            raise ValueError("已保存的转换分段缺失；请从队列移除该任务后重新添加")
    return directory, completed


def run_segmented(
    kind: str, identifier: str, source: Path, options: dict, duration: float,
    command_for_segment: Callable[[float, float, Path], list[str]],
    joined: Path, progress: ProgressCallback | None, control: ProcessControl | None,
    verify_segment: Callable[[Path, float], bool] | None = None,
    fallback_command: Callable[[float, float, Path], list[str]] | None = None,
    audio_final_command: Callable[[Path, Path], list[str]] | None = None,
    video_final_command: Callable[[Path, Path], list[str]] | None = None,
    timeline_durations: list[float] | None = None,
) -> Path:
    """Commit each complete segment, then remux them; cancellation retains committed work.

    Every invocation verifies the source identity and settings. The active segment
    and joined file are disposable; the manifest advances only after a segment
    has been encoded and atomically renamed. Audio callers can supply a final
    encoder when lossless checkpoint segments need one output codec pass.
    """
    directory, completed = _manifest(kind, identifier, source, options, duration)
    total = math.ceil(duration / SEGMENT_SECONDS)
    if timeline_durations is not None and len(timeline_durations) != total:
        raise ValueError("视频分段时间轴与分段数量不匹配")
    if timeline_durations is not None and any(
        not math.isfinite(value) or value <= 0 for value in timeline_durations
    ):
        raise ValueError("视频分段时间轴包含无效时长")
    elapsed_before = 0.0
    extension = ".mp4" if kind == "video" else ".mkv"
    for index in range(completed, total):
        if control and control.cancel_requested.is_set():
            raise UserCancelled("任务已停止，已完成的分段已保留")
        start = index * SEGMENT_SECONDS
        length = min(SEGMENT_SECONDS, duration - start)
        segment = directory / f"{index:06d}{extension}"
        partial = directory / f"{index:06d}.partial{extension}"
        partial.unlink(missing_ok=True)
        segment_elapsed = 0.0
        attempt_elapsed = 0.0

        def report(_percent: float | None, seconds: float, elapsed: float, bitrate: float) -> None:
            nonlocal attempt_elapsed
            attempt_elapsed = max(attempt_elapsed, elapsed)
            if progress:
                position = min(start + seconds, duration)
                progress(min(99.0, position / duration * 100), position,
                         max(0.001, elapsed_before + segment_elapsed + elapsed), bitrate)

        try:
            result = run_ffmpeg_with_progress(
                command_for_segment(start, length, partial), length, report, control,
            )
            if result.returncode:
                raise RuntimeError(f"FFmpeg 分段转换失败：{result.stderr[-1000:]}")
            expected_segment_duration = (
                timeline_durations[index] if timeline_durations is not None else length
            )
            if (partial.is_file() and verify_segment is not None
                    and not verify_segment(partial, expected_segment_duration)
                    and fallback_command is not None):
                LOG.warning("Fast seek produced an invalid %s segment %s; retrying with accurate seek", kind, index)
                partial.unlink()
                segment_elapsed += attempt_elapsed
                attempt_elapsed = 0.0
                result = run_ffmpeg_with_progress(
                    fallback_command(start, length, partial), length, report, control,
                )
                if result.returncode:
                    raise RuntimeError(f"FFmpeg 精确定位转换失败：{result.stderr[-1000:]}")
            if not partial.is_file() or partial.stat().st_size == 0:
                raise RuntimeError("FFmpeg 未生成有效的转换分段")
            if verify_segment is not None and not verify_segment(partial, expected_segment_duration):
                raise RuntimeError("转换分段缺少媒体流或时长异常；已保留之前完成的检查点")
            if _identity(source) != options["source_identity"]:
                raise RuntimeError("转换期间源文件发生变化；已保留检查点供排查")
            partial.replace(segment)
            segment_elapsed += attempt_elapsed
            _atomic_json(directory / "state.json", {
                "version": 1, "source": str(source.resolve()),
                "identity": options["source_identity"], "options": options,
                "duration": duration, "completed": index + 1,
            })
            if progress:
                progress(min(99.0, (start + length) / duration * 100),
                         start + length, max(0.001, elapsed_before + segment_elapsed), 0.0)
        finally:
            partial.unlink(missing_ok=True)
        elapsed_before += segment_elapsed

    if control and control.cancel_requested.is_set():
        raise UserCancelled("任务已停止，已完成的分段已保留")
    # FFmpeg concat's file list lives beside the chunks; simple relative names
    # avoid quoting any user-controlled path in the demuxer script. Matroska
    # rounds each encoded audio chunk's duration; use the intended span so a
    # few milliseconds per chunk do not accumulate into seconds on long jobs.
    listing = directory / "segments.ffconcat"
    listing.write_text("ffconcat version 1.0\n" + "".join(
        f"file '{index:06d}{extension}'\n"
        + (f"duration {timeline_durations[index]:.9f}\n"
           if timeline_durations is not None else
           f"duration {min(SEGMENT_SECONDS, duration - index * SEGMENT_SECONDS):.6f}\n"
           if kind == "audio" else "")
        for index in range(total)
    ), encoding="utf-8")
    if _identity(source) != options["source_identity"]:
        raise RuntimeError("合并前源文件发生变化；已保留检查点供排查")
    joined.unlink(missing_ok=True)
    try:
        if audio_final_command is not None and kind == "audio":
            command = audio_final_command(listing, joined)
        elif video_final_command is not None and kind == "video":
            command = video_final_command(listing, joined)
        else:
            command = ["ffmpeg", "-hide_banner", "-nostdin", "-y", "-loglevel", "error",
                       "-f", "concat", "-safe", "1", "-i", str(listing)]
            if kind == "video":
                # Sparse subtitles cannot be sliced reliably with input seeking.
                # Copy their original timeline only once during final remux.
                command += ["-i", str(source), "-map", "0:v", "-map", "0:a?",
                            "-map", "1:s?", "-map", "1:d?", "-map", "1:t?",
                            "-map_metadata", "1", "-map_chapters", "1"]
            else:
                command += ["-map", "0"]
            # FLAC STREAMINFO carries the first segment's sample count. Re-encoding
            # losslessly writes an accurate count for the whole concatenated stream.
            command += ["-c:a", "flac"] if kind == "audio" and joined.suffix == ".flac" else ["-c", "copy"]
            if kind == "video":
                command += ["-movflags", "+faststart"]
            command += ["-progress", "pipe:1", str(joined)]
        result = run_ffmpeg_with_progress(command, duration, lambda *_: None, control)
        if result.returncode or not joined.is_file() or joined.stat().st_size == 0:
            raise RuntimeError(f"合并转换分段失败：{result.stderr[-1000:]}")
        return joined
    except (UserCancelled, OSError, RuntimeError):
        joined.unlink(missing_ok=True)
        raise
