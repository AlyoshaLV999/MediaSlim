"""Background Qt threads for discovering and extracting audio from videos."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path

from PySide6.QtCore import QThread, Signal

from mediaslim.audio.extract import (
    ExtractOptions,
    collect_extractable_videos,
    extract_audio_from_video,
    probe_extract_source,
)
from mediaslim.media.info import VideoInfo
from mediaslim.video.core import TranscodeStuck, UserCancelled
from mediaslim.video.process import ProcessControl

LOG = logging.getLogger(__name__)


@dataclass
class AudioExtractTask:
    """Queue entry representing a single video-to-audio extraction job."""

    identifier: str
    source: Path
    options: ExtractOptions
    media: VideoInfo
    audio_codec: str | None = None
    status: str = "待开始"
    progress: int = 0
    elapsed_seconds: float = 0.0
    remaining_seconds: float | None = None
    encode_speed: float = 0.0
    output_bitrate_bps: float = 0.0
    output: Path | None = None
    mode_used: str | None = None
    message: str = ""
    source_deleted: bool = False


class AudioExtractImportThread(QThread):
    """Scan folders and probe video audio streams off the UI thread."""

    item_found = Signal(object, object, object)
    error = Signal(str)

    def __init__(self, paths: list[Path], recursive: bool, excluded_dir: Path | None = None) -> None:
        super().__init__()
        self.paths = paths
        self.recursive = recursive
        self.excluded_dir = excluded_dir

    def run(self) -> None:
        try:
            seen: set[Path] = set()
            for path in self.paths:
                for source in collect_extractable_videos(path, self.recursive, self.excluded_dir):
                    if self.isInterruptionRequested():
                        return
                    absolute = source.resolve()
                    if absolute in seen:
                        continue
                    seen.add(absolute)
                    media, audio_codec = probe_extract_source(absolute)
                    self.item_found.emit(absolute, media, audio_codec)
        except OSError as error:
            LOG.warning("Video audio-extract import failed: %s", error)
            self.error.emit(f"视频导入失败：{error}")


class AudioExtractWorker(QThread):
    """Execute one video-to-audio extraction task in a background thread."""

    progress_changed = Signal(str, int, float, float, float, float)
    state_changed = Signal(str, str)
    result_ready = Signal(str, str, object, str, str)

    def __init__(self, task: AudioExtractTask) -> None:
        super().__init__()
        self.task = task
        self.control = ProcessControl(
            state_callback=lambda state: self.state_changed.emit(task.identifier, state)
        )

    def run(self) -> None:
        task = self.task

        def progress(
            value: float | None,
            media_seconds: float,
            elapsed: float,
            output_bitrate: float,
        ) -> None:
            speed = media_seconds / elapsed if elapsed > 0 else 0.0
            duration = task.media.duration_seconds
            remaining = (
                (duration - media_seconds) / speed
                if duration and duration > media_seconds and speed > 0
                else -1.0
            )
            self.progress_changed.emit(
                task.identifier,
                -1 if value is None else int(value),
                elapsed,
                speed,
                remaining,
                output_bitrate,
            )

        try:
            outcome = extract_audio_from_video(
                task.source,
                task.options,
                duration_seconds=task.media.duration_seconds,
                audio_codec=task.audio_codec,
                progress=progress,
                control=self.control,
            )
        except UserCancelled:
            self.result_ready.emit(task.identifier, "已停止", None, "", "任务已停止")
            return
        except TranscodeStuck as error:
            self.result_ready.emit(task.identifier, "失败", None, "", str(error))
            return
        except (OSError, ValueError, RuntimeError) as error:
            LOG.warning("Audio extract failed for %s: %s", task.source, error)
            self.result_ready.emit(task.identifier, "失败", None, "", str(error))
            return

        if outcome["status"] == "success":
            self.result_ready.emit(
                task.identifier,
                "已完成",
                outcome["output"],
                str(outcome.get("mode_used") or ""),
                str(outcome.get("message") or ""),
            )
        else:
            self.result_ready.emit(
                task.identifier,
                "失败",
                None,
                "",
                str(outcome.get("message") or "提取失败"),
            )
