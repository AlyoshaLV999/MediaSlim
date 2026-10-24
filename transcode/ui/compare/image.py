"""Synchronized normalized image comparison with zoom, pan and pixel grids."""
from __future__ import annotations

import math
from pathlib import Path

from PySide6.QtCore import Qt, QTimer, QRectF, QPointF
from PySide6.QtGui import QImage, QPainter, QPen, QColor
from PySide6.QtWidgets import QBoxLayout, QHBoxLayout, QLabel, QPushButton, QVBoxLayout, QWidget
from .image_decode import ImageLoadThread, ImageRegionThread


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
        width, height = self.owner.dimensions[self.index]
        fit = min(self.width() / width, self.height() / height)
        scale = fit * self.owner.zoom
        display_w, display_h = width * scale, height * scale
        cx, cy = self.owner.center
        target = QRectF(self.width() / 2 - cx * display_w,
                        self.height() / 2 - cy * display_h, display_w, display_h)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, scale < 8)
        painter.drawImage(target, image)
        detail = self.owner.details[self.index]
        if detail is not None:
            cropped, (x, y, crop_width, crop_height) = detail
            detail_target = QRectF(target.left() + x * scale, target.top() + y * scale,
                                   crop_width * scale, crop_height * scale)
            painter.drawImage(detail_target, cropped)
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
        width, height = self.owner.dimensions[self.index]
        fit = min(self.width() / width, self.height() / height)
        scale = fit * self.owner.zoom
        delta = event.position() - self._drag
        cx, cy = self.owner.center
        self.owner.center = (min(1., max(0., cx - delta.x() / (width * scale))),
                             min(1., max(0., cy - delta.y() / (height * scale))))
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
        self.dimensions: list[tuple[int, int]] = [(1, 1), (1, 1)]
        self.details: list[tuple[QImage, tuple[int, int, int, int]] | None] = [None, None]
        self.paths: tuple[Path, Path] | None = None
        self.zoom = 1.0
        self.center = (.5, .5)
        self.worker: ImageLoadThread | None = None
        self.detail_worker: ImageRegionThread | None = None
        self.workers: set[ImageLoadThread | ImageRegionThread] = set()
        self._pending_detail = False
        self._detail_timer = QTimer(self)
        self._detail_timer.setSingleShot(True)
        self._detail_timer.setInterval(180)
        self._detail_timer.timeout.connect(self._request_detail)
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
        self.paths = (source, output)
        self.status.setText(f"正在加载：{source.name} / {output.name}…")
        worker = ImageLoadThread(source, output)
        self.worker = worker
        self.workers.add(worker)
        worker.ready.connect(lambda previews, sizes, owned=worker: self._ready(owned, previews, sizes))
        worker.failed.connect(lambda message, owned=worker: self._failed(owned, message))
        worker.finished.connect(lambda owned=worker: self._finished(owned))
        worker.start()

    def _ready(self, worker: ImageLoadThread, previews: tuple[QImage, QImage],
               sizes: tuple[tuple[int, int], tuple[int, int]]) -> None:
        if self.worker is worker:
            self.images = list(previews)
            self.dimensions = list(sizes)
            self.reset_view()
            self.status.setText(self._size_status())

    def _size_status(self) -> str:
        (sw, sh), (ow, oh) = self.dimensions
        return f"原图 {sw}×{sh} · 转换后 {ow}×{oh} · 放大后异步加载当前区域原生细节"

    def _failed(self, worker: ImageLoadThread, message: str) -> None:
        if self.worker is worker:
            self.status.setText(message)

    def _finished(self, worker: ImageLoadThread) -> None:
        self.workers.discard(worker)
        if self.worker is worker:
            self.worker = None
        worker.deleteLater()

    def _visible_crops(self) -> tuple[tuple[int, int, int, int], tuple[int, int, int, int]]:
        """Build padded native-pixel regions for the same normalized center and zoom."""
        crops = []
        cx, cy = self.center
        for canvas, (width, height) in zip(self.canvases, self.dimensions):
            fit = min(max(1, canvas.width()) / width, max(1, canvas.height()) / height)
            scale = fit * self.zoom
            half_x = max(1, canvas.width()) / (2 * width * scale)
            half_y = max(1, canvas.height()) / (2 * height * scale)
            x0 = min(width - 1, max(0, math.floor((cx - half_x * 1.2) * width)))
            y0 = min(height - 1, max(0, math.floor((cy - half_y * 1.2) * height)))
            x1 = min(width, max(x0 + 1, math.ceil((cx + half_x * 1.2) * width)))
            y1 = min(height, max(y0 + 1, math.ceil((cy + half_y * 1.2) * height)))
            crops.append((x0, y0, x1 - x0, y1 - y0))
        return crops[0], crops[1]

    def _request_detail(self) -> None:
        if self.paths is None or any(image is None for image in self.images) or self.zoom <= 1.2:
            return
        if self.detail_worker is not None:
            self._pending_detail = True
            self.detail_worker.requestInterruption()
            return
        self._pending_detail = False
        worker = ImageRegionThread(self.paths, self._visible_crops())
        self.detail_worker = worker
        self.workers.add(worker)
        worker.ready.connect(lambda images, owned=worker: self._detail_ready(owned, images))
        worker.failed.connect(lambda message, owned=worker: self._detail_failed(owned, message))
        worker.finished.connect(lambda owned=worker: self._detail_finished(owned))
        worker.start()

    def _detail_ready(self, worker: ImageRegionThread, images: tuple[QImage, QImage]) -> None:
        if self.detail_worker is worker:
            self.details = list(zip(images, worker.crops))
            self.status.setText(self._size_status())
            for canvas in self.canvases:
                canvas.update()

    def _detail_failed(self, worker: ImageRegionThread, message: str) -> None:
        if self.detail_worker is worker:
            self.status.setText(f"局部清晰预览不可用，仍可使用缩放视图：{message}")

    def _detail_finished(self, worker: ImageRegionThread) -> None:
        self.workers.discard(worker)
        if self.detail_worker is worker:
            self.detail_worker = None
            if self._pending_detail and self.paths is not None:
                self._detail_timer.start(0)
        worker.deleteLater()

    def toggle_layout(self) -> None:
        vertical = self.views.direction() == QBoxLayout.Direction.LeftToRight
        self.views.setDirection(QBoxLayout.Direction.TopToBottom if vertical else QBoxLayout.Direction.LeftToRight)
        self.orientation.setText("左右布局" if vertical else "上下布局")
        self.repaint_views()

    def set_zoom(self, value: float) -> None:
        fits = [min(max(1, canvas.width()) / width, max(1, canvas.height()) / height)
                for canvas, (width, height) in zip(self.canvases, self.dimensions)]
        max_zoom = min(1e8, max(256., 32 / min(fits)))
        self.zoom = min(max_zoom, max(1, value))
        if self.zoom <= 1.2:
            self.details = [None, None]
            self._detail_timer.stop()
            if self.detail_worker:
                self.detail_worker.requestInterruption()
        self.repaint_views()

    def reset_view(self) -> None:
        self.zoom, self.center = 1.0, (.5, .5)
        self.repaint_views()

    def repaint_views(self) -> None:
        for canvas in self.canvases:
            canvas.update()
        if self.paths is not None and self.zoom > 1.2 and all(image is not None for image in self.images):
            self._detail_timer.start()

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        if hasattr(self, "canvases"):
            self.repaint_views()

    def clear(self) -> None:
        self._detail_timer.stop()
        if self.worker:
            self.worker.requestInterruption()
            self.worker = None
        if self.detail_worker:
            self.detail_worker.requestInterruption()
            self.detail_worker = None
        self._pending_detail = False
        self.paths = None
        self.images = [None, None]
        self.details = [None, None]
        self.dimensions = [(1, 1), (1, 1)]
        self.reset_view()

    def shutdown(self) -> bool:
        self.clear()
        for worker in tuple(self.workers):
            worker.requestInterruption()
        stopped = True
        for worker in tuple(self.workers):
            stopped = worker.wait(12000) and stopped
        return stopped
