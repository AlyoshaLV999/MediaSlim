"""Synchronized normalized image comparison with zoom, pan and pixel grids."""

from __future__ import annotations

import logging
import math
from pathlib import Path

from PySide6.QtCore import QPointF, QRectF, Qt, QTimer
from PySide6.QtGui import QColor, QImage, QPainter, QPen
from PySide6.QtWidgets import QBoxLayout, QHBoxLayout, QLabel, QVBoxLayout, QWidget

from mediaslim.ui.components import FlowLayout
from mediaslim.ui.theme import current_palette, text_button, text_label

from .image_cache import ImagePixelCache, file_identity
from .image_decode import (
    MAX_DECODED_SIDE,
    ImageCacheThread,
    ImageLoadThread,
    ImageRegionThread,
)

LOG = logging.getLogger(__name__)


class ImageCanvas(QWidget):
    """Paint one image using its parent's common normalized viewport."""

    def __init__(self, parent: ImageCompareWidget, index: int) -> None:
        super().__init__(parent)
        self.owner = parent
        self.index = index
        self.setObjectName("mediaStage")
        self.setMinimumSize(140, 120)
        self.setMouseTracking(True)
        self._drag = None

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.fillRect(self.rect(), QColor(current_palette().media_stage))
        image = self.owner.images[self.index]
        if image is None:
            return
        width, height = self.owner.dimensions[self.index]
        fit = min(self.width() / width, self.height() / height)
        scale = fit * self.owner.zoom
        display_w, display_h = width * scale, height * scale
        cx, cy = self.owner.center
        target = QRectF(
            self.width() / 2 - cx * display_w,
            self.height() / 2 - cy * display_h,
            display_w,
            display_h,
        )
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, scale < 8)
        painter.drawImage(target, image)
        detail = self.owner.details[self.index]
        if detail is not None:
            cropped, (x, y, crop_width, crop_height) = detail
            detail_target = QRectF(
                target.left() + x * scale,
                target.top() + y * scale,
                crop_width * scale,
                crop_height * scale,
            )
            painter.drawImage(detail_target, cropped)
        if scale >= 8:
            painter.setPen(QPen(QColor(20, 28, 40, 110), 1))
            left = max(0, math.ceil(-target.left() / scale))
            right = min(width, math.floor((self.width() - target.left()) / scale))
            top = max(0, math.ceil(-target.top() / scale))
            bottom = min(height, math.floor((self.height() - target.top()) / scale))
            for x in range(left, right + 1):
                position = target.left() + x * scale
                painter.drawLine(
                    QPointF(position, max(0, target.top())),
                    QPointF(position, min(self.height(), target.bottom())),
                )
            for y in range(top, bottom + 1):
                position = target.top() + y * scale
                painter.drawLine(
                    QPointF(max(0, target.left()), position),
                    QPointF(min(self.width(), target.right()), position),
                )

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
        self.owner.center = (
            min(1.0, max(0.0, cx - delta.x() / (width * scale))),
            min(1.0, max(0.0, cy - delta.y() / (height * scale))),
        )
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
        self._preview_cache: (
            tuple[
                tuple[tuple[Path, int, int, int, int], ...],
                tuple[QImage, QImage, QImage],
                tuple[tuple[int, int], tuple[int, int]],
            ]
            | None
        ) = None
        self._loading_identity: tuple[tuple[Path, int, int, int, int], ...] | None = None
        self.zoom = 1.0
        self.center = (0.5, 0.5)
        self.worker: ImageLoadThread | None = None
        self.detail_worker: ImageRegionThread | None = None
        self.cache_worker: ImageCacheThread | None = None
        self.cache: ImagePixelCache | None = None
        self._retired_caches: set[ImagePixelCache] = set()
        self.workers: set[ImageLoadThread | ImageRegionThread | ImageCacheThread] = set()
        self._pending_detail = False
        self._cache_notice = ""
        self._cache_fallback = False
        self._last_detail_crops: (
            tuple[tuple[int, int, int, int], tuple[int, int, int, int]] | None
        ) = None
        self._detail_timer = QTimer(self)
        self._detail_timer.setSingleShot(True)
        self._detail_timer.setInterval(40)
        self._detail_timer.timeout.connect(self._request_detail)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)
        controls = FlowLayout(h_spacing=8, v_spacing=6)
        self.orientation = text_button("上下布局", icon_name="split")
        self.orientation.clicked.connect(self.toggle_layout)
        reset = text_button("适应窗口", icon_name="fullscreen")
        reset.clicked.connect(self.reset_view)
        self.difference_button = text_button("隐藏差分", icon_name="compare")
        self.difference_button.setCheckable(True)
        self.difference_button.setChecked(True)
        self.difference_button.setToolTip(
            "黑色表示可见颜色相同，亮处表示变化；RGB 通道差异放大 4 倍"
        )
        self.difference_button.toggled.connect(self._toggle_difference)
        controls.addWidget(self.orientation)
        controls.addWidget(reset)
        controls.addWidget(self.difference_button)
        controls.addWidget(text_label("滚轮缩放 · 拖动平移 · 高倍率像素网格", "muted"))
        layout.addLayout(controls)

        self.views = QHBoxLayout()
        self.canvases = [ImageCanvas(self, index) for index in range(3)]
        for name, canvas in zip(("原图", "转换后", "差分 · 亮处为变化"), self.canvases):
            host = QWidget()
            column = QVBoxLayout(host)
            column.setContentsMargins(0, 0, 0, 0)
            column.setSpacing(4)
            column.addWidget(text_label(name, "sectionTitle"))
            column.addWidget(canvas, 1)
            self.views.addWidget(host, 1)
            if name.startswith("差分"):
                self.diff_host = host
        layout.addLayout(self.views, 1)
        self.status = text_label("从输出页选择图像对比", "muted", wrap=True)
        layout.addWidget(self.status)

    def load_pair(self, source: Path, output: Path) -> None:
        self.clear()
        self.paths = (source, output)
        try:
            identity = self._cache_key(self.paths)
        except OSError as error:
            self.status.setText(f"无法读取对比文件：{error}")
            return
        self._loading_identity = identity
        if self._preview_cache and self._preview_cache[0] == identity:
            self.images = list(self._preview_cache[1])
            dimensions = self._preview_cache[2]
            self.dimensions = [dimensions[0], dimensions[1], dimensions[0]]
            self.reset_view()
            self.status.setText(self._size_status())
            self._start_cache(dimensions, identity)
            return
        self.status.setText(f"正在加载：{source.name} / {output.name}…")
        worker = ImageLoadThread(source, output)
        self.worker = worker
        self.workers.add(worker)
        worker.ready.connect(
            lambda previews, sizes, owned=worker: self._ready(owned, previews, sizes)
        )
        worker.failed.connect(
            lambda message, owned=worker: self._failed(owned, message)
        )
        worker.finished.connect(lambda owned=worker: self._finished(owned))
        worker.start()

    def _ready(
        self,
        worker: ImageLoadThread,
        previews: tuple[QImage, QImage, QImage],
        sizes: tuple[tuple[int, int], tuple[int, int]],
    ) -> None:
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
            self._start_cache(sizes, current_identity)

    @staticmethod
    def _cache_key(
        paths: tuple[Path, Path],
    ) -> tuple[tuple[Path, int, int, int, int], ...]:
        return file_identity(paths)

    def _size_status(self) -> str:
        (sw, sh), (ow, oh) = self.dimensions[:2]
        return (
            f"原图 {sw}×{sh} · 转换后 {ow}×{oh} · 差分为可见 RGB 绝对差 ×4，"
            f"黑色为相同（非画质评分）{self._cache_notice}"
        )

    def _start_cache(
        self,
        sizes: tuple[tuple[int, int], tuple[int, int]],
        identity: tuple[tuple[Path, int, int, int, int], ...],
    ) -> None:
        if self.paths is None:
            return
        if all(max(size) <= MAX_DECODED_SIDE for size in sizes):
            self._cache_notice = "；预览已包含原始像素"
            self.status.setText(self._size_status())
            return
        try:
            cache = ImagePixelCache(self.paths, sizes, identity)
        except OSError as error:
            self._cache_notice = f"；临时缓存不可用：{error}"
            self.status.setText(self._size_status())
            return
        self.cache = cache
        self._cache_fallback = False
        self._cache_notice = "；正在准备快速局部预览…"
        self.status.setText(self._size_status())
        worker = ImageCacheThread(cache)
        self.cache_worker = worker
        self.workers.add(worker)
        worker.ready.connect(lambda owned=worker: self._cache_ready(owned))
        worker.failed.connect(
            lambda message, owned=worker: self._cache_failed(owned, message)
        )
        worker.finished.connect(lambda owned=worker: self._cache_finished(owned))
        worker.start()

    def _cache_ready(self, worker: ImageCacheThread) -> None:
        if self.cache_worker is not worker:
            return
        try:
            unchanged = (
                self.paths is not None
                and self._cache_key(self.paths) == worker.cache.identity
            )
        except OSError:
            unchanged = False
        if not unchanged:
            self._cache_failed(worker, "对比文件在缓存时发生变化")
            return
        self._cache_notice = "；局部缓存已就绪"
        self._cache_fallback = False
        self.status.setText(self._size_status())
        self._last_detail_crops = None
        if self.detail_worker is not None:
            self._pending_detail = True
            self.detail_worker.requestInterruption()
        elif self._needs_detail():
            self._detail_timer.start(0)

    def _cache_failed(self, worker: ImageCacheThread, message: str) -> None:
        if self.cache_worker is worker:
            self._cache_notice = f"；{message}"
            self._cache_fallback = True
            self.status.setText(self._size_status())
            if self._needs_detail():
                self._detail_timer.start(0)

    def _cache_finished(self, worker: ImageCacheThread) -> None:
        self.workers.discard(worker)
        if self.cache_worker is worker:
            if (
                worker.cache.ready
                and not self._cache_fallback
                and self._cache_notice != "；局部缓存已就绪"
            ):
                self._cache_ready(worker)
            elif worker.failure and not self._cache_fallback:
                self._cache_failed(worker, worker.failure)
            self.cache_worker = None
        worker.deleteLater()
        self._reap_caches()

    def _reap_caches(self) -> None:
        active = {getattr(worker, "cache", None) for worker in self.workers}
        for cache in tuple(self._retired_caches):
            if cache not in active:
                try:
                    cache.close()
                except OSError:
                    LOG.exception("Could not release image comparison cache")
                else:
                    self._retired_caches.discard(cache)

    def _failed(self, worker: ImageLoadThread, message: str) -> None:
        if self.worker is worker:
            self.status.setText(message)

    def _finished(self, worker: ImageLoadThread) -> None:
        self.workers.discard(worker)
        if self.worker is worker:
            self.worker = None
        worker.deleteLater()

    def _visible_crops(
        self, padding: float = 1.0
    ) -> tuple[tuple[int, int, int, int], tuple[int, int, int, int]]:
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
    def _covers(
        available: tuple[int, int, int, int], visible: tuple[int, int, int, int]
    ) -> bool:
        ax, ay, aw, ah = available
        x, y, width, height = visible
        return ax <= x and ay <= y and ax + aw >= x + width and ay + ah >= y + height

    def _needs_detail(self) -> bool:
        """Avoid I/O while preview or a cached crop already resolves this viewport."""
        if (
            self.paths is None
            or self.zoom <= 1.2
            or any(image is None for image in self.images[:2])
        ):
            return False
        visible = self._visible_crops()
        for index, canvas in enumerate(self.canvases[:2]):
            width, height = self.dimensions[index]
            scale = min(canvas.width() / width, canvas.height() / height) * self.zoom
            preview = self.images[index]
            assert preview is not None
            if preview.width() == width and preview.height() == height:
                continue
            if (
                preview.width() >= width * scale / 1.2
                and preview.height() >= height * scale / 1.2
            ):
                continue
            detail = self.details[index]
            if detail and self._covers(detail[1], visible[index]):
                cropped, (_, _, crop_w, crop_h) = detail
                if cropped.width() == crop_w and cropped.height() == crop_h:
                    continue
                if (
                    cropped.width() >= crop_w * scale / 1.2
                    and cropped.height() >= crop_h * scale / 1.2
                ):
                    continue
            return True
        return False

    def _request_detail(self) -> None:
        if not self._needs_detail():
            return
        if (
            self.cache_worker is not None
            and not self._cache_fallback
            and self.cache is not None
            and not self.cache.ready
        ):
            return
        try:
            if (
                self.paths is None
                or self._cache_key(self.paths) != self._loading_identity
            ):
                self.status.setText("对比文件已变化，请从输出页重新选择")
                return
        except OSError as error:
            self.status.setText(f"无法读取对比文件：{error}")
            return
        visible = self._visible_crops()
        if self.detail_worker is not None:
            if all(
                self._covers(crop, view)
                for crop, view in zip(self.detail_worker.crops, visible)
            ):
                self._pending_detail = True
                return
            self._pending_detail = True
            if self.cache is None or not self.cache.ready:
                self.detail_worker.requestInterruption()
            return
        self._pending_detail = False
        crops = self._visible_crops(padding=1.6)
        if crops == self._last_detail_crops:
            return
        self._last_detail_crops = crops
        worker = ImageRegionThread(self.paths, crops, self.cache)
        self.detail_worker = worker
        self.workers.add(worker)
        worker.ready.connect(
            lambda images, owned=worker: self._detail_ready(owned, images)
        )
        worker.failed.connect(
            lambda message, owned=worker: self._detail_failed(owned, message)
        )
        worker.finished.connect(lambda owned=worker: self._detail_finished(owned))
        worker.start()

    def _detail_ready(
        self, worker: ImageRegionThread, images: tuple[QImage, QImage, QImage]
    ) -> None:
        if self.detail_worker is worker:
            if all(
                self._covers(crop, visible)
                for crop, visible in zip(worker.crops, self._visible_crops())
            ):
                self.details = list(zip(images, (*worker.crops, worker.crops[0])))
                self.status.setText(self._size_status())
                for canvas in self.canvases:
                    canvas.update()
            else:
                self._pending_detail = True

    def _detail_failed(self, worker: ImageRegionThread, message: str) -> None:
        if self.detail_worker is worker:
            self.status.setText(f"局部清晰预览不可用，仍可使用缩放视图：{message}")
            self._pending_detail = False
            self._detail_timer.stop()
            self._last_detail_crops = None

    def _detail_finished(self, worker: ImageRegionThread) -> None:
        self.workers.discard(worker)
        if self.detail_worker is worker:
            self.detail_worker = None
            if self._pending_detail and self.paths is not None:
                self._detail_timer.start(0)
        worker.deleteLater()
        self._reap_caches()

    def toggle_layout(self) -> None:
        vertical = self.views.direction() == QBoxLayout.Direction.LeftToRight
        self.views.setDirection(
            QBoxLayout.Direction.TopToBottom
            if vertical
            else QBoxLayout.Direction.LeftToRight
        )
        self.orientation.setText("左右布局" if vertical else "上下布局")
        self.repaint_views()

    def _toggle_difference(self, visible: bool) -> None:
        self.diff_host.setVisible(visible)
        self.difference_button.setText("隐藏差分" if visible else "显示差分")
        self.repaint_views()

    def set_zoom(self, value: float) -> None:
        fits = [
            min(max(1, canvas.width()) / width, max(1, canvas.height()) / height)
            for canvas, (width, height) in zip(self.canvases[:2], self.dimensions[:2])
        ]
        max_zoom = min(1e8, max(256.0, 32 / min(fits)))
        self.zoom = min(max_zoom, max(1, value))
        if self.zoom <= 1.2:
            self.details = [None] * 3
            self._detail_timer.stop()
            if self.detail_worker:
                self.detail_worker.requestInterruption()
                self.detail_worker = None
        self.repaint_views()

    def reset_view(self) -> None:
        self.zoom, self.center = 1.0, (0.5, 0.5)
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
        if self.cache_worker:
            self.cache_worker.requestInterruption()
            self.cache_worker = None
        if self.cache:
            self._retired_caches.add(self.cache)
            self.cache = None
        self._pending_detail = False
        self._cache_notice = ""
        self._cache_fallback = False
        self._last_detail_crops = None
        self._loading_identity = None
        self.paths = None
        self.images = [None] * 3
        self.details = [None] * 3
        self.dimensions = [(1, 1)] * 3
        self.reset_view()
        self._reap_caches()

    def shutdown(self) -> bool:
        self.clear()
        self._preview_cache = None
        for worker in tuple(self.workers):
            worker.requestInterruption()
        stopped = True
        for worker in tuple(self.workers):
            stopped = worker.wait(12000) and stopped
        if stopped:
            for cache in tuple(self._retired_caches):
                try:
                    cache.close()
                except OSError:
                    LOG.exception("Could not release image comparison cache on shutdown")
                else:
                    self._retired_caches.discard(cache)
        return stopped
