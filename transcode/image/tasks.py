"""Background image discovery and independent cancellable encoding tasks."""
from __future__ import annotations

import logging
import subprocess
import threading
from dataclasses import dataclass
from pathlib import Path

from PySide6.QtCore import Qt, QThread, Signal
from PySide6.QtGui import QImage, QImageReader

from transcode.video.core import UserCancelled
from .core import ImageInfo, ImageOptions, archive_image_output, collect_images, convert_image, probe_image

LOG = logging.getLogger(__name__)


def read_thumbnail(path: Path) -> QImage:
    """Read a small image even when Qt has no plugin for JPEG XL."""
    reader = QImageReader(str(path))
    reader.setAutoTransform(True)
    size = reader.size()
    if size.isValid():
        reader.setScaledSize(size.scaled(88, 70, Qt.AspectRatioMode.KeepAspectRatio))
    thumbnail = reader.read()
    if thumbnail.isNull():
        command = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin",
                   "-i", str(path), "-frames:v", "1", "-vf",
                   "scale=88:70:force_original_aspect_ratio=decrease",
                   "-f", "image2pipe", "-vcodec", "png", "pipe:1"]
        decoded = subprocess.run(command, capture_output=True, timeout=8, check=False)
        if decoded.returncode == 0:
            thumbnail = QImage.fromData(decoded.stdout, "PNG")
    return thumbnail


@dataclass
class ImageTask:
    """A queue entry whose settings are rebound before each worker launch."""

    identifier: str
    source: Path
    options: ImageOptions
    media: ImageInfo
    auto_archive: bool = False
    status: str = "待开始"
    ready: bool = False
    output: Path | None = None
    message: str = ""


class ImageImportThread(QThread):
    """Scan, probe, and generate bounded thumbnails away from the UI thread."""

    found = Signal(object, object, object)
    error = Signal(str)

    def __init__(self, paths: list[Path], recursive: bool, output_dir: Path) -> None:
        super().__init__()
        self.paths, self.recursive, self.output_dir = paths, recursive, output_dir

    def run(self) -> None:
        seen: set[Path] = set()
        try:
            for path in collect_images(self.paths, self.recursive, self.output_dir):
                if self.isInterruptionRequested():
                    return
                resolved = path.resolve()
                if resolved in seen:
                    continue
                seen.add(resolved)
                try:
                    info = probe_image(resolved)
                    thumbnail = read_thumbnail(resolved)
                    self.found.emit(resolved, info, thumbnail)
                except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as error:
                    LOG.warning("Cannot import image %s: %s", resolved, error)
                    self.error.emit(f"跳过 {resolved.name}：{error}")
        except OSError as error:
            LOG.warning("Image directory scan failed: %s", error)
            self.error.emit(f"图像扫描失败：{error}")


class ImageThumbnailThread(QThread):
    """Refresh preview icons of persisted rows without blocking window startup."""

    ready = Signal(str, object)

    def __init__(self, sources: list[tuple[str, Path]]) -> None:
        super().__init__()
        self.sources = sources

    def run(self) -> None:
        for identifier, path in self.sources:
            if self.isInterruptionRequested():
                return
            try:
                thumbnail = read_thumbnail(path)
                if not thumbnail.isNull():
                    self.ready.emit(identifier, thumbnail)
            except (OSError, RuntimeError, subprocess.TimeoutExpired) as error:
                LOG.warning("Cannot restore image thumbnail %s: %s", path, error)


class ImageWorker(QThread):
    """Own one FFmpeg image encode and communicate final state on the GUI thread."""

    result_ready = Signal(str, str, object, str)
    state_changed = Signal(str, str)

    def __init__(self, task: ImageTask) -> None:
        super().__init__()
        self.task = task
        self.cancel_requested = threading.Event()

    def run(self) -> None:
        task = self.task
        output: Path | None = None
        try:
            before = task.source.stat()
            output = convert_image(task.source, task.options, task.media, self)
            if self.cancel_requested.is_set():
                status, message = "已停止", "转换已完成，停止操作取消归档；输出已保留"
            elif task.auto_archive:
                self.state_changed.emit(task.identifier, "归档中")
                status, output, message = archive_image_output(task.source, output, before)
            else:
                status, message = "已完成", "图像转换完成"
            self.result_ready.emit(task.identifier, status, output, message)
            LOG.info("Image converted %s -> %s (%s)", task.source, output, status)
        except UserCancelled:
            self.result_ready.emit(task.identifier, "已停止", output, "任务已停止；重新开始将从头编码")
        except (OSError, ValueError, RuntimeError) as error:
            LOG.exception("Image conversion failed: %s", task.source)
            self.result_ready.emit(task.identifier, "失败", output, str(error))
