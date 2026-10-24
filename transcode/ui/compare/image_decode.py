"""Bounded FFmpeg image previews and visible-region decodes outside the GUI thread."""
from __future__ import annotations

import subprocess
import time
from pathlib import Path

from PySide6.QtCore import QThread, Signal
from PySide6.QtGui import QImage

from transcode.image.core import probe_image
from .image_difference import visual_difference

MAX_DECODED_SIDE = 1536
DECODE_TIMEOUT_SECONDS = 90


def _decode_png(path: Path, filters: str, worker: QThread) -> QImage:
    """Decode bounded output in a child process, kill it promptly on cancellation."""
    process = subprocess.Popen(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-i", str(path),
         "-map", "0:v:0", "-frames:v", "1", "-vf", filters,
         "-f", "image2pipe", "-vcodec", "png", "pipe:1"],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    deadline = time.monotonic() + DECODE_TIMEOUT_SECONDS
    try:
        while True:
            if worker.isInterruptionRequested():
                raise InterruptedError("图像预览已取消")
            if time.monotonic() >= deadline:
                raise RuntimeError(f"图像解码超时：{path.name}")
            try:
                data, error = process.communicate(timeout=.2)
                if process.returncode:
                    raise RuntimeError(f"图像解码失败：{path.name}：{error.decode(errors='replace')[-300:]}")
                image = QImage.fromData(data, "PNG")
                if image.isNull():
                    raise RuntimeError(f"图像预览无效：{path.name}")
                return image
            except subprocess.TimeoutExpired:
                continue
    finally:
        if process.poll() is None:
            process.kill()
        process.communicate()


class ImageLoadThread(QThread):
    """Load small previews and native dimensions without a source pixel limit."""

    ready = Signal(object, object)
    failed = Signal(str)

    def __init__(self, source: Path, output: Path) -> None:
        super().__init__()
        self.paths = source, output

    def run(self) -> None:
        try:
            previews: list[QImage] = []
            dimensions: list[tuple[int, int]] = []
            for path in self.paths:
                if self.isInterruptionRequested():
                    return
                info = probe_image(path)
                width, height = info.width, info.height
                filters = (f"scale={min(MAX_DECODED_SIDE, width)}:"
                           f"{min(MAX_DECODED_SIDE, height)}:force_original_aspect_ratio=decrease")
                previews.append(_decode_png(path, filters, self))
                dimensions.append((width, height))
            if not self.isInterruptionRequested():
                previews.append(visual_difference(previews[0], previews[1]))
                self.ready.emit(tuple(previews), tuple(dimensions))
        except InterruptedError:
            pass
        except (OSError, RuntimeError, ValueError, MemoryError) as error:
            if not self.isInterruptionRequested():
                self.failed.emit(str(error))


class ImageRegionThread(QThread):
    """Decode matching visible areas, preserving native pixels when they fit."""

    ready = Signal(object)
    failed = Signal(str)

    def __init__(self, paths: tuple[Path, Path],
                 crops: tuple[tuple[int, int, int, int], tuple[int, int, int, int]]) -> None:
        super().__init__()
        self.paths = paths
        self.crops = crops

    def run(self) -> None:
        try:
            images: list[QImage] = []
            for path, (x, y, width, height) in zip(self.paths, self.crops):
                if self.isInterruptionRequested():
                    return
                filters = (f"crop={width}:{height}:{x}:{y}:exact=1,"
                           f"scale={min(MAX_DECODED_SIDE, width)}:"
                           f"{min(MAX_DECODED_SIDE, height)}:force_original_aspect_ratio=decrease")
                images.append(_decode_png(path, filters, self))
            if not self.isInterruptionRequested():
                images.append(visual_difference(images[0], images[1]))
                self.ready.emit(tuple(images))
        except InterruptedError:
            pass
        except (OSError, RuntimeError, ValueError, MemoryError) as error:
            if not self.isInterruptionRequested():
                self.failed.emit(str(error))
