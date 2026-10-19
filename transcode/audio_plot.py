"""Shared-timebase waveform, spectrum, and frequency-difference painting."""

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QColor, QPainter, QPen
from PySide6.QtWidgets import QWidget

from .audio_visualization import AudioAnalysis, BAND_COUNT, MIN_DB


class AudioPlot(QWidget):
    """Render a fixed-size audio summary with externally controlled zoom and pan."""

    zoom_requested = Signal(float, float)

    def __init__(self, difference: bool = False) -> None:
        super().__init__()
        self.analysis: AudioAnalysis | None = None
        self.difference = difference
        self.spectrum = False
        self.view_start = 0.0
        self.view_span = 1.0
        self.playhead = 0.0
        self.setMinimumHeight(104 if difference else 122)
        self.setToolTip("Ctrl + 滚轮缩放时间范围；下方滚动条移动窗口")

    def set_timeline(self, start: float, span: float, playhead: float) -> None:
        self.view_start, self.view_span, self.playhead = start, max(0.1, span), playhead
        self.update()

    def wheelEvent(self, event) -> None:
        if event.modifiers() & Qt.KeyboardModifier.ControlModifier:
            steps = event.angleDelta().y() / 120
            if steps:
                self.zoom_requested.emit(max(0.0, min(1.0, event.position().x() / max(1, self.width()))),
                                         steps)
                event.accept()
                return
        super().wheelEvent(event)

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.fillRect(self.rect(), QColor("#101d30"))
        width, height = self.width(), self.height()
        if width <= 0 or height <= 0:
            return
        painter.setPen(QColor("#c5d3e5"))
        if not self.analysis or not self.analysis.bins:
            painter.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter,
                             "分析中…" if not self.difference else "等待音频差异分析…")
            painter.end()
            return
        start, end = self.view_start, self.view_start + self.view_span
        painter.setClipRect(self.rect())
        for item in self.analysis.bins:
            if item.end < start:
                continue
            if item.start > end:
                break
            left = (item.start - start) / self.view_span * width
            right = (item.end - start) / self.view_span * width
            x = int(left)
            cell_width = max(1, int(right - left + 0.5))
            if self.difference or self.spectrum:
                bands = item.bands
                band_height = height / BAND_COUNT
                for row, value in enumerate(bands):
                    intensity = (min(1.0, value / 30.0) if self.difference
                                 else max(0.0, min(1.0, (value - MIN_DB) / -MIN_DB)))
                    if self.difference:
                        color = QColor.fromRgbF(0.11 + 0.83 * intensity,
                                                 0.20 + 0.51 * (1 - intensity),
                                                 0.30 + 0.16 * (1 - intensity))
                    else:
                        color = QColor.fromRgbF(0.09 + 0.85 * intensity,
                                                 0.16 + 0.64 * intensity,
                                                 0.26 + 0.18 * intensity)
                    y = height - int((row + 1) * band_height)
                    painter.fillRect(x, y, cell_width, max(1, int(band_height + 1)), color)
            else:
                painter.setPen(QPen(QColor("#4ad5cc"), max(1, cell_width)))
                amplitude = max(1, int(item.peak * (height - 12) / 2))
                painter.drawLine(x, height // 2 - amplitude, x, height // 2 + amplitude)
        if start <= self.playhead <= end:
            painter.setPen(QPen(QColor("#fce48a"), 2))
            x = int((self.playhead - start) / self.view_span * width)
            painter.drawLine(x, 0, x, height)
        def clock(seconds: float) -> str:
            minutes, remainder = divmod(max(0, int(seconds)), 60)
            return f"{minutes:02d}:{remainder:02d}"

        scale = f"{clock(start)} – {clock(end)}"
        if self.spectrum or self.difference:
            scale += "   低频 ↓ / 高频 ↑ (16 kHz)"
        label_width = min(width - 4, painter.fontMetrics().horizontalAdvance(scale) + 12)
        if label_width > 0:
            painter.fillRect(2, 2, label_width, 20, QColor("#101d30"))
            painter.setPen(QColor("#f1f5fb"))
            painter.drawText(7, 17, scale)
        painter.end()
