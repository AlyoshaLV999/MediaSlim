"""Synchronized normalized image comparison with zoom, pan and pixel grids."""
from __future__ import annotations

import math
import subprocess
import time
from pathlib import Path

from PySide6.QtCore import Qt, QThread, Signal, QRectF, QPointF
from PySide6.QtGui import QImage, QImageReader, QPainter, QPen, QColor
from PySide6.QtWidgets import QBoxLayout, QHBoxLayout, QLabel, QPushButton, QVBoxLayout, QWidget
from transcode.image.core import probe_image


MAX_PREVIEW_PIXELS = 24_000_000


class ImageLoadThread(QThread):
    """Decode two images without blocking Qt's event loop."""

    ready = Signal(object, object)
    failed = Signal(str)

    def __init__(self, source: Path, output: Path) -> None:
        super().__init__()
        self.paths = source, output

    def _decode_with_ffmpeg(self, path: Path) -> QImage:
        process = subprocess.Popen(
            ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin",
             "-i", str(path), "-frames:v", "1", "-f", "image2pipe",
             "-vcodec", "png", "pipe:1"], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        deadline = time.monotonic() + 90
        try:
            while True:
                if self.isInterruptionRequested():
                    raise RuntimeError("图像加载已取消")
                if time.monotonic() >= deadline:
                    raise RuntimeError(f"图像解码超时：{path.name}")
                try:
                    data, _error = process.communicate(timeout=.2)
                    return QImage.fromData(data, "PNG") if process.returncode == 0 else QImage()
                except subprocess.TimeoutExpired:
                    continue
        finally:
            if process.poll() is None:
                process.kill()
            process.communicate()

    def run(self) -> None:
        try:
            result = []
            for path in self.paths:
                if self.isInterruptionRequested():
                    return
                reader = QImageReader(str(path))
                reader.setAutoTransform(True)
                info = probe_image(path)
                if info.width * info.height > MAX_PREVIEW_PIXELS:
                    raise ValueError("图像超过 2400 万像素，对比预览暂不支持")
                image = reader.read()
                if image.isNull():
                    image = self._decode_with_ffmpeg(path)
                if image.isNull():
                    raise ValueError(f"无法显示 {path.name}：Qt 与 FFmpeg 均未能解码")
                result.append(image)
            if not self.isInterruptionRequested():
                self.ready.emit(*result)
        except (OSError, ValueError, MemoryError, subprocess.TimeoutExpired) as error:
            if not self.isInterruptionRequested():
                self.failed.emit(str(error))


class ImageCanvas(QWidget):
    """Paint one image using its parent's common normalized viewport."""

    def __init__(self, parent: ImageCompareWidget, index: int) -> None:
        super().__init__(parent)
        self.owner = parent
        self.index = index
        self.setMinimumSize(160, 120)
        self.setMouseTracking(True)
        self.setStyleSheet("background: #17212d;")
        self._drag = None

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.fillRect(self.rect(), QColor("#17212d"))
        image = self.owner.images[self.index]
        if image is None:
            return
        width, height = image.width(), image.height()
        fit = min(self.width() / width, self.height() / height)
        scale = fit * self.owner.zoom
        display_w, display_h = width * scale, height * scale
        cx, cy = self.owner.center
        target = QRectF(self.width() / 2 - cx * display_w,
                        self.height() / 2 - cy * display_h, display_w, display_h)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, scale < 8)
        painter.drawImage(target, image)
        if scale >= 8:
            painter.setPen(QPen(QColor(20, 28, 40, 110), 1))
            left = max(0, math.ceil(-target.left() / scale))
            right = min(width, math.floor((self.width() - target.left()) / scale))
            top = max(0, math.ceil(-target.top() / scale))
            bottom = min(height, math.floor((self.height() - target.top()) / scale))
            for x in range(left, right + 1):
                position = target.left() + x * scale
                painter.drawLine(QPointF(position, max(0, target.top())),
                                 QPointF(position, min(self.height(), target.bottom())))
            for y in range(top, bottom + 1):
                position = target.top() + y * scale
                painter.drawLine(QPointF(max(0, target.left()), position),
                                 QPointF(min(self.width(), target.right()), position))

    def wheelEvent(self, event) -> None:
        if self.owner.images[self.index] is None:
            return
        factor = 1.2 ** (event.angleDelta().y() / 120)
        self.owner.set_zoom(self.owner.zoom * factor)
        event.accept()

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self._drag = event.position()
            self.setCursor(Qt.CursorShape.ClosedHandCursor)

    def mouseMoveEvent(self, event) -> None:
        if self._drag is None or self.owner.images[self.index] is None:
            return
        image = self.owner.images[self.index]
        fit = min(self.width() / image.width(), self.height() / image.height())
        scale = fit * self.owner.zoom
        delta = event.position() - self._drag
        cx, cy = self.owner.center
        self.owner.center = (cx - delta.x() / (image.width() * scale),
                             cy - delta.y() / (image.height() * scale))
        self._drag = event.position()
        self.owner.repaint_views()

    def mouseReleaseEvent(self, event) -> None:
        self._drag = None
        self.unsetCursor()


class ImageCompareWidget(QWidget):
    """Keep both images on one relative viewport and choose horizontal/vertical layout."""

    def __init__(self) -> None:
        super().__init__()
        self.images: list[QImage | None] = [None, None]
        self.zoom = 1.0
        self.center = (.5, .5)
        self.worker: ImageLoadThread | None = None
        self.workers: set[ImageLoadThread] = set()
        layout = QVBoxLayout(self)
        controls = QHBoxLayout()
        self.orientation = QPushButton("上下布局")
        self.orientation.clicked.connect(self.toggle_layout)
        reset = QPushButton("适应窗口")
        reset.clicked.connect(self.reset_view)
        controls.addWidget(self.orientation)
        controls.addWidget(reset)
        controls.addWidget(QLabel("滚轮同步缩放 · 拖动同步平移 · 高倍率显示像素网格"))
        controls.addStretch()
        layout.addLayout(controls)
        self.views = QHBoxLayout()
        self.canvases = [ImageCanvas(self, 0), ImageCanvas(self, 1)]
        for name, canvas in zip(("原图", "转换后"), self.canvases):
            host = QWidget()
            column = QVBoxLayout(host)
            column.setContentsMargins(0, 0, 0, 0)
            column.addWidget(QLabel(name))
            column.addWidget(canvas, 1)
            self.views.addWidget(host, 1)
        layout.addLayout(self.views, 1)
        self.status = QLabel("从输出页选择图像对比")
        layout.addWidget(self.status)

    def load_pair(self, source: Path, output: Path) -> None:
        self.clear()
        self.status.setText(f"正在加载：{source.name} / {output.name}…")
        worker = ImageLoadThread(source, output)
        self.worker = worker
        self.workers.add(worker)
        worker.ready.connect(lambda a, b, owned=worker: self._ready(owned, a, b))
        worker.failed.connect(lambda message, owned=worker: self._failed(owned, message))
        worker.finished.connect(lambda owned=worker: self._finished(owned))
        worker.start()

    def _ready(self, worker: ImageLoadThread, source: QImage, output: QImage) -> None:
        if self.worker is worker:
            self.images = [source, output]
            self.reset_view()
            self.status.setText(f"原图 {source.width()}×{source.height()} · 转换后 {output.width()}×{output.height()}")

    def _failed(self, worker: ImageLoadThread, message: str) -> None:
        if self.worker is worker:
            self.status.setText(message)

    def _finished(self, worker: ImageLoadThread) -> None:
        self.workers.discard(worker)
        if self.worker is worker:
            self.worker = None
        worker.deleteLater()

    def toggle_layout(self) -> None:
        vertical = self.views.direction() == QBoxLayout.Direction.LeftToRight
        self.views.setDirection(QBoxLayout.Direction.TopToBottom if vertical else QBoxLayout.Direction.LeftToRight)
        self.orientation.setText("左右布局" if vertical else "上下布局")
        self.repaint_views()

    def set_zoom(self, value: float) -> None:
        self.zoom = min(256, max(1, value))
        self.repaint_views()

    def reset_view(self) -> None:
        self.zoom, self.center = 1.0, (.5, .5)
        self.repaint_views()

    def repaint_views(self) -> None:
        for canvas in self.canvases:
            canvas.update()

    def clear(self) -> None:
        if self.worker:
            self.worker.requestInterruption()
            self.worker = None
        self.images = [None, None]
        self.reset_view()

    def shutdown(self) -> bool:
        self.clear()
        for worker in tuple(self.workers):
            worker.requestInterruption()
        return all(worker.wait(12000) for worker in tuple(self.workers))
