"""Bounded image previews and regions, with optional memory-mapped pixels."""
from __future__ import annotations

import logging
import subprocess
import time
from pathlib import Path

from PySide6.QtCore import QThread, Signal, QRectF, Qt
from PySide6.QtGui import QImage, QPainter

from transcode.image.core import probe_image
from .image_cache import ImagePixelCache
from .image_difference import visual_difference

LOG = logging.getLogger(__name__)
MAX_DECODED_SIDE = 2048
DECODE_TIMEOUT_SECONDS = 90


def _target_size(width: int, height: int) -> tuple[int, int]:
    factor = min(1., MAX_DECODED_SIDE / max(width, height))
    return max(1, round(width * factor)), max(1, round(height * factor))


def _decode_raw(path: Path, filters: str, size: tuple[int, int], worker: QThread) -> QImage:
    """Stream only bounded RGBA output; avoid PNG encoding on every region."""
    process = subprocess.Popen(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-i", str(path),
         "-map", "0:v:0", "-frames:v", "1", "-vf", filters,
         "-pix_fmt", "rgba", "-f", "rawvideo", "pipe:1"],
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
                width, height = size
                if len(data) != width * height * 4:
                    raise RuntimeError(f"图像预览尺寸不符：{path.name}")
                image = QImage(data, width, height, width * 4, QImage.Format.Format_RGBA8888).copy()
                if image.isNull():
                    raise RuntimeError(f"图像预览无效：{path.name}")
                return image
            except subprocess.TimeoutExpired:
                continue
    finally:
        if process.poll() is None:
            process.kill()
        process.communicate()


def _cached_region(cache: ImagePixelCache, index: int,
                   crop: tuple[int, int, int, int]) -> QImage | None:
    """Render a bounded result straight from mapped native pixels."""
    with cache.mapped(index) as pixels:
        if pixels is None:
            return None
        full_width, full_height = cache.sizes[index]
        source = QImage(pixels, full_width, full_height, full_width * 4,
                        QImage.Format.Format_RGBA8888)
        if source.isNull():
            raise RuntimeError("图像缓存映射无效")
        x, y, width, height = crop
        target_width, target_height = _target_size(width, height)
        if (width, height) == (target_width, target_height):
            region = source.copy(x, y, width, height)
        else:
            region = QImage(target_width, target_height, QImage.Format.Format_RGBA8888)
            region.fill(Qt.GlobalColor.transparent)
            painter = QPainter(region)
            try:
                painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
                painter.drawImage(QRectF(0, 0, target_width, target_height), source,
                                  QRectF(x, y, width, height))
            finally:
                painter.end()
            del painter
        del source
        return region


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
                target = _target_size(width, height)
                previews.append(_decode_raw(path, f"scale={target[0]}:{target[1]}", target, self))
                dimensions.append((width, height))
            if not self.isInterruptionRequested():
                previews.append(visual_difference(previews[0], previews[1]))
                self.ready.emit(tuple(previews), tuple(dimensions))
        except InterruptedError:
            pass
        except (OSError, RuntimeError, ValueError, MemoryError) as error:
            if not self.isInterruptionRequested():
                self.failed.emit(str(error))


class ImageCacheThread(QThread):
    """Warm a pair's native-pixel cache after its first previews appear."""

    ready = Signal()
    failed = Signal(str)

    def __init__(self, cache: ImagePixelCache) -> None:
        super().__init__()
        self.cache = cache
        self.failure: str | None = None

    def run(self) -> None:
        try:
            reason = self.cache.capacity_error()
            if reason:
                self.failure = reason
                self.failed.emit(reason)
                return
            self.cache.build(self)
            if not self.isInterruptionRequested():
                self.ready.emit()
        except InterruptedError:
            pass
        except (OSError, RuntimeError, ValueError) as error:
            if not self.isInterruptionRequested():
                self.failure = str(error)
                self.failed.emit(self.failure)


class ImageRegionThread(QThread):
    """Decode matching visible areas, preserving native pixels when they fit."""

    ready = Signal(object)
    failed = Signal(str)

    def __init__(self, paths: tuple[Path, Path],
                 crops: tuple[tuple[int, int, int, int], tuple[int, int, int, int]],
                 cache: ImagePixelCache | None = None) -> None:
        super().__init__()
        self.paths = paths
        self.crops = crops
        self.cache = cache

    def run(self) -> None:
        try:
            images: list[QImage] = []
            for index, (path, (x, y, width, height)) in enumerate(zip(self.paths, self.crops)):
                if self.isInterruptionRequested():
                    return
                image = None
                if self.cache is not None:
                    try:
                        image = _cached_region(self.cache, index, (x, y, width, height))
                    except (OSError, TypeError, ValueError, RuntimeError, BufferError) as error:
                        LOG.warning("Mapped image region unavailable: %s", error)
                if image is None:
                    target = _target_size(width, height)
                    filters = f"crop={width}:{height}:{x}:{y}:exact=1,scale={target[0]}:{target[1]}"
                    image = _decode_raw(path, filters, target, self)
                images.append(image)
            if not self.isInterruptionRequested():
                images.append(visual_difference(images[0], images[1]))
                self.ready.emit(tuple(images))
        except InterruptedError:
            pass
        except (OSError, RuntimeError, ValueError, MemoryError) as error:
            if not self.isInterruptionRequested():
                self.failed.emit(str(error))
