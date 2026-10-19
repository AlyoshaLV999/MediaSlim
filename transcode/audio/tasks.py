"""Audio queue records, import probing, and conversion workers."""
from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path

from PySide6.QtCore import QThread, Signal

from .core import (AudioInfo, AudioOptions, archive_audio_output, collect_audio,
                   probe_audio, transcode_audio)
from transcode.video.core import TranscodeStuck, UserCancelled
from transcode.video.process import ProcessControl
from transcode.video.resume import checkpoint_media_seconds

LOG = logging.getLogger(__name__)

@dataclass
class AudioTask:
    """A source file and its immutable encoding settings plus mutable queue state."""

    identifier: str
    source: Path
    options: AudioOptions
    media: AudioInfo
    auto_archive: bool = False
    status: str = "待开始"
    ready: bool = False
    progress: int = 0
    elapsed_seconds: float = 0.0
    remaining_seconds: float | None = None
    encode_speed: float = 0.0
    output_bitrate_bps: float = 0.0
    output: Path | None = None
    message: str = ""


class AudioImportThread(QThread):
    """Discover and probe audio files without blocking the GUI event loop."""

    item_found = Signal(object, object)
    error = Signal(str)

    def __init__(self, paths: list[Path], recursive: bool, options: AudioOptions) -> None:
        super().__init__()
        self.paths = paths
        self.recursive = recursive
        self.options = options

    def run(self) -> None:
        try:
            seen: set[Path] = set()
            for path in self.paths:
                for source in collect_audio(path, self.recursive, self.options.output_dir):
                    if self.isInterruptionRequested():
                        return
                    absolute = source.resolve()
                    if absolute in seen:
                        continue
                    seen.add(absolute)
                    self.item_found.emit(absolute, probe_audio(absolute))
        except OSError as error:
            LOG.warning("Audio import failed: %s", error)
            self.error.emit(f"音频导入失败：{error}")


class AudioWorker(QThread):
    """Own one FFmpeg process and send progress and completion to the UI thread."""

    progress_changed = Signal(str, int, float, float, float, float)
    state_changed = Signal(str, str)
    result_ready = Signal(str, str, object, str)

    def __init__(self, task: AudioTask) -> None:
        super().__init__()
        self.task = task
        self.control = ProcessControl(
            state_callback=lambda state: self.state_changed.emit(task.identifier, state)
        )

    def run(self) -> None:
        task = self.task
        output: Path | None = None
        initial_media_seconds = 0.0

        def progress(value: float | None, media_seconds: float, elapsed: float,
                     output_bitrate: float) -> None:
            processed = max(0.0, media_seconds - initial_media_seconds)
            speed = processed / elapsed if elapsed > 0 else 0.0
            duration = task.media.duration_seconds
            remaining = ((duration - media_seconds) / speed
                         if duration and duration > media_seconds and speed > 0 else -1.0)
            self.progress_changed.emit(
                task.identifier, -1 if value is None else int(value), elapsed,
                speed, remaining, output_bitrate,
            )

        try:
            initial_media_seconds = checkpoint_media_seconds("audio", task.identifier)
            source_stat = task.source.stat()
            output = transcode_audio(task.source, task.options, task.media, progress,
                                     self.control, checkpoint_id=task.identifier)
            if self.control.cancel_requested.is_set():
                status, message = "已停止", "转码已完成，但停止操作取消了归档；输出文件已保留"
            elif task.auto_archive:
                self.state_changed.emit(task.identifier, "archiving")
                status, output, message = archive_audio_output(
                    task.source, output, source_stat,
                )
            else:
                status, message = "已完成", "音频转码完成"
            self.result_ready.emit(task.identifier, status, output, message)
            LOG.info("Audio converted %s -> %s", task.source, output)
        except UserCancelled:
            self.result_ready.emit(task.identifier, "已停止", None, "任务已停止，已完成分段可在下次启动时续做")
        except (OSError, ValueError, RuntimeError, TranscodeStuck) as error:
            LOG.exception("Audio conversion failed: %s", task.source)
            self.result_ready.emit(task.identifier, "失败", output, str(error))


