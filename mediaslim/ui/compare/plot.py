"""Shared-timebase waveform, spectrum, and frequency-difference painting."""

from PySide6.QtCore import QPointF, QRectF, Qt, Signal
from PySide6.QtGui import QColor, QImage, QPainter, QPainterPath, QPen, QPolygonF
from PySide6.QtWidgets import QWidget

from mediaslim.audio.visualization import BAND_COUNT, MIN_DB, AudioAnalysis
from mediaslim.ui.theme import current_palette


class AudioPlot(QWidget):
    """Render a fixed-size audio summary with externally controlled zoom and pan."""

    zoom_requested = Signal(float, float)
    scrub_started = Signal()
    seek_requested = Signal(float)
    scrub_finished = Signal()

    def __init__(self, difference: bool = False) -> None:
        super().__init__()
        self.analysis: AudioAnalysis | None = None
        self.difference = difference
        self.spectrum = False
        self.view_start = 0.0
        self.view_span = 1.0
        self.playhead = 0.0
        self._scrubbing = False
        self._spectrogram_analysis: AudioAnalysis | None = None
        self._spectrogram: QImage | None = None
        self.setMinimumHeight(104 if difference else 122)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setCursor(Qt.CursorShape.CrossCursor)
        self.setToolTip("单击或拖动播放游标定位；Ctrl + 滚轮缩放时间范围；下方滚动条移动窗口")

    def set_timeline(self, start: float, span: float, playhead: float) -> None:
        self.view_start, self.view_span, self.playhead = start, max(0.1, span), playhead
        self.update()

    def wheelEvent(self, event) -> None:
        if event.modifiers() & Qt.KeyboardModifier.ControlModifier:
            steps = event.angleDelta().y() / 120
            if steps:
                self.zoom_requested.emit(
                    max(0.0, min(1.0, event.position().x() / max(1, self.width()))),
                    steps,
                )
                event.accept()
                return
        super().wheelEvent(event)

    def _time_at(self, x: float) -> float:
        return self.view_start + max(0.0, min(1.0, x / max(1, self.width()))) * self.view_span

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self.setFocus()
            self._scrubbing = True
            self.scrub_started.emit()
            self.seek_requested.emit(self._time_at(event.position().x()))
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:
        if self._scrubbing:
            self.seek_requested.emit(self._time_at(event.position().x()))
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:
        if self._scrubbing and event.button() == Qt.MouseButton.LeftButton:
            self.seek_requested.emit(self._time_at(event.position().x()))
            self._scrubbing = False
            self.scrub_finished.emit()
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        palette = current_palette()
        stage = QColor(palette.media_stage)
        painter.fillRect(self.rect(), stage)
        width, height = self.width(), self.height()
        if width <= 0 or height <= 0:
            return
        painter.setPen(QColor("#c5d3e5"))
        if not self.analysis or not self.analysis.bins:
            self._spectrogram_analysis = None
            self._spectrogram = None
            painter.drawText(
                self.rect(),
                Qt.AlignmentFlag.AlignCenter,
                "分析中…" if not self.difference else "等待音频差异分析…",
            )
        start, end = self.view_start, self.view_start + self.view_span
        painter.save()
        painter.setClipRect(self.rect())
        items = (
            (
                self.analysis.bins
                if self.difference or self.spectrum
                else (self.analysis.waveform or self.analysis.bins)
            )
            if self.analysis
            else ()
        )
        visible = [item for item in items if item.end >= start and item.start <= end]
        if visible:
            if self.difference or self.spectrum:
                self._paint_spectrum(painter, width, height, start, end)
            else:
                self._paint_waveform(painter, visible, width, height, start)
        if start <= self.playhead <= end:
            x = int((self.playhead - start) / self.view_span * width)
            painter.setPen(QPen(QColor("#121619"), 4))
            painter.drawLine(x, 0, x, height)
            painter.setPen(QPen(QColor("#ffe07a"), 2))
            painter.drawLine(x, 0, x, height)
            painter.setBrush(QColor("#ffe07a"))
            painter.drawPolygon(QPolygonF((QPointF(x - 5, 0), QPointF(x + 5, 0), QPointF(x, 8))))

        def clock(seconds: float) -> str:
            minutes, remainder = divmod(max(0, int(seconds)), 60)
            return f"{minutes:02d}:{remainder:02d}"

        scale = f"{clock(start)} – {clock(end)}"
        if self.spectrum or self.difference:
            scale += "   低频 ↓ / 高频 ↑ (16 kHz)"
        label_width = min(width - 4, painter.fontMetrics().horizontalAdvance(scale) + 12)
        if label_width > 0:
            painter.fillRect(2, 2, label_width, 20, stage)
            painter.setPen(QColor("#f1f5fb"))
            painter.drawText(7, 17, scale)
        painter.restore()

        if self.hasFocus():
            painter.setPen(QPen(QColor(palette.focus_ring), 2))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawRect(self.rect().adjusted(1, 1, -1, -1))
        painter.end()

    def _paint_waveform(
        self,
        painter: QPainter,
        bins: list,
        width: int,
        height: int,
        start: float,
    ) -> None:
        """Draw actual signed extrema as a continuous waveform envelope."""
        columns: dict[int, tuple[float, float]] = {}
        for item in bins:
            left = max(0, int((item.start - start) / self.view_span * width))
            right = min(width - 1, int((item.end - start) / self.view_span * width))
            for x in range(left, max(left, right) + 1):
                low, high = columns.get(x, (1.0, -1.0))
                columns[x] = min(low, item.minimum), max(high, item.maximum)
        if not columns:
            return
        center, scale = height / 2, (height - 14) / 2
        top = QPainterPath()
        bottom = QPainterPath()
        for index, x in enumerate(sorted(columns)):
            low, high = columns[x]
            upper, lower = QPointF(x, center - high * scale), QPointF(x, center - low * scale)
            if index == 0:
                top.moveTo(upper)
                bottom.moveTo(lower)
            else:
                top.lineTo(upper)
                bottom.lineTo(lower)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setPen(QPen(QColor("#4ad5cc"), 1))
        painter.drawPath(top)
        painter.drawPath(bottom)
        painter.setPen(QPen(QColor("#338d99"), 1))
        for x, (low, high) in columns.items():
            painter.drawLine(QPointF(x, center - high * scale), QPointF(x, center - low * scale))

    def _paint_spectrum(
        self,
        painter: QPainter,
        width: int,
        height: int,
        start: float,
        end: float,
    ) -> None:
        """Scale a time-frequency raster smoothly, while retaining bounded source data."""
        assert self.analysis is not None
        bins = self.analysis.bins
        if self._spectrogram_analysis is not self.analysis:
            raster = QImage(len(bins), BAND_COUNT, QImage.Format.Format_RGB32)
            colors = []
            for step in range(256):
                intensity = step / 255
                colors.append(
                    (
                        QColor.fromRgbF(
                            0.11 + 0.83 * intensity,
                            0.20 + 0.51 * (1 - intensity),
                            0.30 + 0.16 * (1 - intensity),
                        )
                        if self.difference
                        else QColor.fromRgbF(
                            0.09 + 0.85 * intensity,
                            0.16 + 0.64 * intensity,
                            0.26 + 0.18 * intensity,
                        )
                    ).rgb()
                )
            for column, item in enumerate(bins):
                for row, value in enumerate(item.bands):
                    intensity = (
                        min(1.0, value / 30.0)
                        if self.difference
                        else max(0.0, min(1.0, (value - MIN_DB) / -MIN_DB))
                    )
                    raster.setPixel(
                        column,
                        BAND_COUNT - row - 1,
                        colors[round(intensity * 255)],
                    )
            self._spectrogram = raster
            self._spectrogram_analysis = self.analysis
        first = next(index for index, item in enumerate(bins) if item.end >= start)
        last = len(bins) - next(
            index for index, item in enumerate(reversed(bins)) if item.start <= end
        )
        x = (bins[first].start - start) / self.view_span * width
        right = (bins[last - 1].end - start) / self.view_span * width
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
        painter.drawImage(
            QRectF(x, 0, right - x, height),
            self._spectrogram,
            QRectF(first, 0, last - first, BAND_COUNT),
        )
