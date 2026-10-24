"""Video queue records and cancellable background workers."""
from __future__ import annotations

import logging
import subprocess
from dataclasses import dataclass
from pathlib import Path

from PySide6.QtCore import QThread, Signal

from transcode.video.archive import archive_transcoded_videos
from transcode.video.core import collect_videos, ensure_tools
from transcode.media.info import VideoInfo, probe_media
from transcode.video.process import ProcessControl, transcode_video
from transcode.video.resume import checkpoint_media_seconds

LOG = logging.getLogger(__name__)

@dataclass
class Task:
    """A queue item stores settings rebound before an idle conversion starts."""

    identifier: str
    source: Path
    codec: str
    encoder: str
    crf: int
    preset: str
    fps: float | None
    max_bitrate: str | None
    output_dir: Path
    auto_archive: bool
    preserve_source: bool
    container: str = "mp4"
    media: VideoInfo = VideoInfo()
    ready: bool = False
    status: str = "待开始"
    progress: int = 0
    elapsed_seconds: float = 0.0
    remaining_seconds: float | None = None
    encode_speed: float = 0.0
    output_bitrate_bps: float = 0.0
    result: dict | None = None


@dataclass(frozen=True)
class ConversionSettings:
    """Validated controls for import discovery or a worker about to start."""

    codec: str
    encoder: str
    crf: int
    preset: str
    fps: float | None
    max_bitrate: str | None
    output_dir: Path
    auto_archive: bool
    preserve_source: bool
    container: str = "mp4"


class ImportThread(QThread):
    """Discover videos and decode preview frames without blocking Qt's event loop."""

    item_found = Signal(str, bytes, object)
    error = Signal(str)
    count_found = Signal(int)

    def __init__(self, path: Path, recursive: bool, output_dir: Path,
                 files: list[Path] | None = None) -> None:
        super().__init__()
        self.path, self.recursive, self.output_dir = path, recursive, output_dir
        self.files = files

    def run(self) -> None:
        try:
            videos = (self.files if self.files is not None else
                      collect_videos(self.path, self.recursive, self.output_dir))
            self.count_found.emit(len(videos))
            for video in videos:
                if self.isInterruptionRequested():
                    break
                info = probe_media(video)
                if self.isInterruptionRequested():
                    break
                image = b""
                try:
                    result = subprocess.run([
                        "ffmpeg", "-hide_banner", "-loglevel", "error", "-ss", "1",
                        "-i", str(video), "-frames:v", "1", "-vf", "scale=96:-2",
                        "-f", "image2pipe", "-vcodec", "mjpeg", "pipe:1",
                    ], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=8, check=False)
                    if result.returncode == 0:
                        image = result.stdout
                except (OSError, subprocess.TimeoutExpired):
                    pass  # The item remains usable without a preview.
                self.item_found.emit(str(video), image, info)
        except (OSError, ValueError) as error:
            self.error.emit(f"扫描失败：{error}")
            LOG.exception("Import failed: %s", self.path)


class TaskThread(QThread):
    """Run one transcoding or archiving operation and emit only Qt signals."""

    progress_changed = Signal(str, int, float, float, float, float)
    state_changed = Signal(str, str)
    result_ready = Signal(str, object)

    def __init__(self, task: Task, archive_only: bool = False) -> None:
        super().__init__()
        self.task = task
        self.archive_only = archive_only
        self.control = ProcessControl(
            state_callback=lambda state: self.state_changed.emit(task.identifier, state)
        )

    def run(self) -> None:
        task = self.task
        initial_media_seconds = 0.0

        def progress(value: float | None, media_seconds: float, elapsed: float,
                     output_bitrate: float) -> None:
            processed = max(0.0, media_seconds - initial_media_seconds)
            speed = processed / elapsed if elapsed > 0 else 0.0
            duration = task.media.duration_seconds
            remaining = ((duration - media_seconds) / speed
                         if duration and duration > media_seconds and speed > 0 else -1.0)
            self.progress_changed.emit(task.identifier,
                                       -1 if value is None else int(value),
                                       elapsed, speed, remaining, output_bitrate)

        try:
            if self.archive_only:
                assert task.result is not None
                result = archive_transcoded_videos([dict(task.result)], task.preserve_source)[0]
            else:
                initial_media_seconds = checkpoint_media_seconds("video", task.identifier)
                ensure_tools(task.codec, task.encoder)
                source_stat = task.source.stat()
                task.output_dir.mkdir(parents=True, exist_ok=True)
                result = transcode_video(
                    task.source, task.codec, task.crf, task.preset, task.fps,
                    task.max_bitrate, task.output_dir, "force", False, 0.03,
                    progress_callback=progress, control=self.control, encoder=task.encoder,
                    checkpoint_id=task.identifier, container=task.container,
                )
                result["source_identity"] = (
                    source_stat.st_dev, source_stat.st_ino,
                    source_stat.st_size, source_stat.st_mtime_ns,
                )
                if (task.auto_archive and result["status"] in {"success", "low_saving"}
                        and not self.control.cancel_requested.is_set()):
                    self.state_changed.emit(task.identifier, "archiving")
                    result = archive_transcoded_videos([result], task.preserve_source)[0]
            self.result_ready.emit(task.identifier, result)
            LOG.info("Task %s %s: %s", task.identifier, result["status"], task.source)
        except Exception as error:
            # This is the worker boundary: always signal failure to the UI.
            LOG.exception("Task failed: %s", task.source)
            self.result_ready.emit(task.identifier, {
                "status": "error", "input": task.source, "output": None,
                "message": str(error), "archived_to": None,
            })


