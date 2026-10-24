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
    """Keep both images and an optional difference pane on one normalized viewport."""

    def __init__(self) -> None:
        super().__init__()
        self.images: list[QImage | None] = [None, None, None]
        self.dimensions: list[tuple[int, int]] = [(1, 1)] * 3
        self.details: list[tuple[QImage, tuple[int, int, int, int]] | None] = [None] * 3
        self.paths: tuple[Path, Path] | None = None
        self._preview_cache: tuple[tuple[tuple[Path, int, int, int, int], ...],
                                   tuple[QImage, QImage, QImage],
                                   tuple[tuple[int, int], tuple[int, int]]] | None = None
        self._loading_identity: tuple[tuple[Path, int, int, int, int], ...] | None = None
        self.zoom = 1.0
        self.center = (.5, .5)
        self.worker: ImageLoadThread | None = None
        self.detail_worker: ImageRegionThread | None = None
        self.workers: set[ImageLoadThread | ImageRegionThread] = set()
        self._pending_detail = False
        self._last_detail_crops: tuple[tuple[int, int, int, int], tuple[int, int, int, int]] | None = None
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
        self.difference_button = QPushButton("隐藏差分")
        self.difference_button.setCheckable(True)
        self.difference_button.setChecked(True)
        self.difference_button.setToolTip("黑色表示可见颜色相同，亮处表示变化；RGB 通道差异放大 4 倍")
        self.difference_button.toggled.connect(self._toggle_difference)
        controls.addWidget(self.orientation)
        controls.addWidget(reset)
        controls.addWidget(self.difference_button)
        controls.addWidget(QLabel("滚轮缩放 · 拖动平移 · 高倍率像素网格"))
        controls.addStretch()
        layout.addLayout(controls)
        self.views = QHBoxLayout()
        self.canvases = [ImageCanvas(self, index) for index in range(3)]
        for name, canvas in zip(("原图", "转换后", "差分 · 亮处为变化"), self.canvases):
            host = QWidget()
            column = QVBoxLayout(host)
            column.setContentsMargins(0, 0, 0, 0)
            column.addWidget(QLabel(name))
            column.addWidget(canvas, 1)
            self.views.addWidget(host, 1)
            if name.startswith("差分"):
                self.diff_host = host
        layout.addLayout(self.views, 1)
        self.status = QLabel("从输出页选择图像对比")
        self.status.setWordWrap(True)
        layout.addWidget(self.status)

    def load_pair(self, source: Path, output: Path) -> None:
        self.clear()
        self.paths = (source, output)
        try:
            identity = self._cache_key(self.paths)
        except OSError as error:
            self.status.setText(f"无法读取对比文件：{error}")
            return
        if self._preview_cache and self._preview_cache[0] == identity:
            self.images = list(self._preview_cache[1])
            dimensions = self._preview_cache[2]
            self.dimensions = [dimensions[0], dimensions[1], dimensions[0]]
            self.reset_view()
            self.status.setText(self._size_status())
            return
        self.status.setText(f"正在加载：{source.name} / {output.name}…")
        worker = ImageLoadThread(source, output)
        self._loading_identity = identity
        self.worker = worker
        self.workers.add(worker)
        worker.ready.connect(lambda previews, sizes, owned=worker: self._ready(owned, previews, sizes))
        worker.failed.connect(lambda message, owned=worker: self._failed(owned, message))
        worker.finished.connect(lambda owned=worker: self._finished(owned))
        worker.start()

    def _ready(self, worker: ImageLoadThread, previews: tuple[QImage, QImage, QImage],
               sizes: tuple[tuple[int, int], tuple[int, int]]) -> None:
        if self.worker is worker:
            try:
                current_identity = self._cache_key(worker.paths)
            except OSError:
                current_identity = None
            if current_identity != self._loading_identity:
                self.status.setText("对比文件在加载时发生变化，请从输出页重新选择")
                return
            self._preview_cache = (current_identity, previews, sizes)
            self.images = list(previews)
            self.dimensions = [sizes[0], sizes[1], sizes[0]]
            self.reset_view()
            self.status.setText(self._size_status())

    @staticmethod
    def _cache_key(paths: tuple[Path, Path]) -> tuple[tuple[Path, int, int, int, int], ...]:
        return tuple((path, (stat := path.stat()).st_dev, stat.st_ino,
                      stat.st_size, stat.st_mtime_ns) for path in paths)

    def _size_status(self) -> str:
        (sw, sh), (ow, oh) = self.dimensions[:2]
        return (f"原图 {sw}×{sh} · 转换后 {ow}×{oh} · 放大后加载局部细节；"
                "差分为可见 RGB 绝对差 ×4，黑色为相同（非画质评分）")

    def _failed(self, worker: ImageLoadThread, message: str) -> None:
        if self.worker is worker:
            self.status.setText(message)

    def _finished(self, worker: ImageLoadThread) -> None:
        self.workers.discard(worker)
        if self.worker is worker:
            self.worker = None
        worker.deleteLater()

    def _visible_crops(self, padding: float = 1.0) -> tuple[tuple[int, int, int, int], tuple[int, int, int, int]]:
        """Build native-pixel regions for the shared normalized center and zoom."""
        crops = []
        cx, cy = self.center
        for canvas, (width, height) in zip(self.canvases[:2], self.dimensions[:2]):
            fit = min(max(1, canvas.width()) / width, max(1, canvas.height()) / height)
            scale = fit * self.zoom
            half_x = max(1, canvas.width()) / (2 * width * scale)
            half_y = max(1, canvas.height()) / (2 * height * scale)
            x0 = min(width - 1, max(0, math.floor((cx - half_x * padding) * width)))
            y0 = min(height - 1, max(0, math.floor((cy - half_y * padding) * height)))
            x1 = min(width, max(x0 + 1, math.ceil((cx + half_x * padding) * width)))
            y1 = min(height, max(y0 + 1, math.ceil((cy + half_y * padding) * height)))
            crops.append((x0, y0, x1 - x0, y1 - y0))
        return crops[0], crops[1]

    @staticmethod
    def _covers(available: tuple[int, int, int, int],
                visible: tuple[int, int, int, int]) -> bool:
        ax, ay, aw, ah = available
        x, y, width, height = visible
        return ax <= x and ay <= y and ax + aw >= x + width and ay + ah >= y + height

    def _needs_detail(self) -> bool:
        """Avoid I/O while preview or a cached crop already resolves this viewport."""
        if self.paths is None or self.zoom <= 1.2 or any(image is None for image in self.images[:2]):
            return False
        visible = self._visible_crops()
        for index, canvas in enumerate(self.canvases[:2]):
            width, height = self.dimensions[index]
            scale = min(canvas.width() / width, canvas.height() / height) * self.zoom
            preview = self.images[index]
            assert preview is not None
            if preview.width() >= width * scale / 1.2 and preview.height() >= height * scale / 1.2:
                continue
            detail = self.details[index]
            if detail and self._covers(detail[1], visible[index]):
                cropped, (_, _, crop_w, crop_h) = detail
                if cropped.width() >= crop_w * scale / 1.2 and cropped.height() >= crop_h * scale / 1.2:
                    continue
            return True
        return False

    def _request_detail(self) -> None:
        if not self._needs_detail():
            return
        visible = self._visible_crops()
        if self.detail_worker is not None:
            if all(self._covers(crop, view) for crop, view in zip(self.detail_worker.crops, visible)):
                return
            self._pending_detail = True
            self.detail_worker.requestInterruption()
            return
        self._pending_detail = False
        crops = self._visible_crops(padding=2.0)
        if crops == self._last_detail_crops:
            return
        self._last_detail_crops = crops
        worker = ImageRegionThread(self.paths, crops)
        self.detail_worker = worker
        self.workers.add(worker)
        worker.ready.connect(lambda images, owned=worker: self._detail_ready(owned, images))
        worker.failed.connect(lambda message, owned=worker: self._detail_failed(owned, message))
        worker.finished.connect(lambda owned=worker: self._detail_finished(owned))
        worker.start()

    def _detail_ready(self, worker: ImageRegionThread,
                      images: tuple[QImage, QImage, QImage]) -> None:
        if self.detail_worker is worker:
            self.details = list(zip(images, (*worker.crops, worker.crops[0])))
            self.status.setText(self._size_status())
            for canvas in self.canvases:
                canvas.update()

    def _detail_failed(self, worker: ImageRegionThread, message: str) -> None:
        if self.detail_worker is worker:
            self.status.setText(f"局部清晰预览不可用，仍可使用缩放视图：{message}")
            self._last_detail_crops = None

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

    def _toggle_difference(self, visible: bool) -> None:
        self.diff_host.setVisible(visible)
        self.difference_button.setText("隐藏差分" if visible else "显示差分")
        self.repaint_views()

    def set_zoom(self, value: float) -> None:
        fits = [min(max(1, canvas.width()) / width, max(1, canvas.height()) / height)
                for canvas, (width, height) in zip(self.canvases[:2], self.dimensions[:2])]
        max_zoom = min(1e8, max(256., 32 / min(fits)))
        self.zoom = min(max_zoom, max(1, value))
        if self.zoom <= 1.2:
            self.details = [None] * 3
            self._detail_timer.stop()
            if self.detail_worker:
                self.detail_worker.requestInterruption()
                self.detail_worker = None
        self.repaint_views()

    def reset_view(self) -> None:
        self.zoom, self.center = 1.0, (.5, .5)
        self.details = [None] * 3
        self._last_detail_crops = None
        self._detail_timer.stop()
        if self.detail_worker is not None:
            self.detail_worker.requestInterruption()
            self.detail_worker = None
        self.repaint_views()

    def repaint_views(self) -> None:
        for canvas in self.canvases:
            canvas.update()
        if self._needs_detail():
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
        self._last_detail_crops = None
        self._loading_identity = None
        self.paths = None
        self.images = [None] * 3
        self.details = [None] * 3
        self.dimensions = [(1, 1)] * 3
        self.reset_view()

    def shutdown(self) -> bool:
        self.clear()
        self._preview_cache = None
        for worker in tuple(self.workers):
            worker.requestInterruption()
        stopped = True
        for worker in tuple(self.workers):
            stopped = worker.wait(12000) and stopped
        return stopped
