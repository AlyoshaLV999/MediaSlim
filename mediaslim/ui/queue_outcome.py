"""Compact queue progress and completed-result presentation."""

import math
import time
from pathlib import Path
from typing import Protocol

from PySide6.QtCore import Qt
from PySide6.QtGui import QResizeEvent
from PySide6.QtWidgets import (
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QProgressBar,
    QSizePolicy,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from mediaslim.media.info import format_media_size
from mediaslim.ui.theme import repolish


class MediaDuration(Protocol):
    duration_seconds: float | None


class ProgressData(Protocol):
    """The task fields needed to paint progress without owning queue state."""

    progress: int
    elapsed_seconds: float
    remaining_seconds: float | None
    encode_speed: float
    output_bitrate_bps: float
    media: MediaDuration


def _duration(seconds: float) -> str:
    total = max(0, int(seconds))
    hours, remainder = divmod(total, 3600)
    minutes, remaining_seconds = divmod(remainder, 60)
    if hours:
        return f"{hours}h {minutes}m {remaining_seconds}s"
    if minutes:
        return f"{minutes}m {remaining_seconds}s"
    return f"{remaining_seconds}s"


def _bitrate(bitrate: float) -> str:
    return (
        f"{bitrate / 1_000_000:.2f} Mbps"
        if bitrate >= 1_000_000
        else f"{bitrate / 1_000:.0f} kbps"
    )


class ElidedLabel(QLabel):
    """Keep one-line queue metrics readable while exposing their complete text."""

    def __init__(self) -> None:
        super().__init__()
        self.full_text = ""
        self.setTextFormat(Qt.TextFormat.PlainText)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)

    def set_full_text(self, value: str) -> None:
        self.full_text = value
        self.setToolTip(value)
        self._elide()

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        self._elide()

    def _elide(self) -> None:
        available = max(0, self.contentsRect().width())
        text = self.fontMetrics().elidedText(
            self.full_text, Qt.TextElideMode.ElideRight, available
        )
        if text != self.text():
            self.setText(text)


class QueueOutcomeWidget(QStackedWidget):
    """Show an uncluttered progress summary or a copyable output location."""

    def __init__(self) -> None:
        super().__init__()
        progress_page = QWidget()
        progress_layout = QVBoxLayout(progress_page)
        progress_layout.setContentsMargins(6, 4, 6, 4)
        progress_layout.setSpacing(3)
        self.progress_bar = QProgressBar()
        self.progress_bar.setObjectName("queueProgress")
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.progress_bar.setFixedHeight(22)
        self.primary = ElidedLabel()
        self.primary.setObjectName("outcomePrimary")
        self.secondary = ElidedLabel()
        self.secondary.setObjectName("outcomeSecondary")
        self.secondary.setProperty("tone", "neutral")
        self._last_secondary_update = 0.0
        progress_layout.addWidget(self.progress_bar)
        progress_layout.addWidget(self.primary)
        progress_layout.addWidget(self.secondary)
        progress_layout.addStretch()
        self.addWidget(progress_page)

        result_page = QWidget()
        result_layout = QVBoxLayout(result_page)
        result_layout.setContentsMargins(6, 4, 6, 4)
        result_layout.setSpacing(4)
        self.result_name = ElidedLabel()
        self.result_name.setObjectName("outcomePrimary")
        result_layout.addWidget(self.result_name)
        self.location_row = QWidget()
        location_layout = QHBoxLayout(self.location_row)
        location_layout.setContentsMargins(0, 0, 0, 0)
        location_layout.setSpacing(4)
        location_layout.addWidget(QLabel("位置"))
        self.location = QLineEdit()
        self.location.setReadOnly(True)
        self.location.setAccessibleName("输出文件完整路径，可选择复制")
        self.location.setMinimumHeight(28)
        location_layout.addWidget(self.location, 1)
        result_layout.addWidget(self.location_row)
        self.result_message = QLabel()
        self.result_message.setObjectName("outcomeMessage")
        self.result_message.setProperty("tone", "neutral")
        self.result_message.setWordWrap(True)
        self.result_message.setTextFormat(Qt.TextFormat.PlainText)
        result_layout.addWidget(self.result_message)
        result_layout.addStretch()
        self.addWidget(result_page)

    def _set_secondary_tone(self, tone: str) -> None:
        if self.secondary.property("tone") != tone:
            self.secondary.setProperty("tone", tone)
            repolish(self.secondary)

    def _set_result_tone(self, tone: str) -> None:
        if self.result_message.property("tone") != tone:
            self.result_message.setProperty("tone", tone)
            repolish(self.result_message)

    def show_progress(
        self,
        task: ProgressData,
        *,
        audio_projection_bps: float | None = None,
        audio_estimate_note: str = "",
    ) -> None:
        """Show progress and two stable lines; retain complete metrics in tooltips."""
        progress = max(0, min(task.progress, 100))
        if self.progress_bar.value() != progress:
            self.progress_bar.setValue(progress)
        elapsed = task.elapsed_seconds
        if not math.isfinite(elapsed) or elapsed <= 0:
            self.primary.set_full_text("等待转码进度…")
            if self.secondary.full_text:
                self.secondary.set_full_text("")
            if not self.secondary.isHidden():
                self.secondary.hide()
            self._set_secondary_tone("neutral")
            self._last_secondary_update = 0.0
        else:
            speed = (
                f"{task.encode_speed:.2f}×"
                if math.isfinite(task.encode_speed) and task.encode_speed > 0
                else "计算中"
            )
            remaining = self._remaining(task.remaining_seconds)
            self.primary.set_full_text(
                f"剩余 {remaining}  ·  速度 {speed}  ·  已用 {_duration(elapsed)}"
            )
            bitrate = task.output_bitrate_bps
            if audio_projection_bps is not None:
                duration = task.media.duration_seconds
                projection = (
                    audio_projection_bps * duration / 8
                    if duration
                    and math.isfinite(duration)
                    and duration > 0
                    and math.isfinite(audio_projection_bps)
                    and audio_projection_bps > 0
                    else None
                )
                source_size = getattr(task.media, "size_bytes", None)
                if projection is not None and math.isfinite(projection):
                    summary = f"预计输出 {format_media_size(projection)}"
                    tone = "neutral"
                    if isinstance(source_size, (int, float)) and source_size > 0:
                        if projection < source_size:
                            summary += "  ·  预计小于源文件 ↓"
                            tone = "positive"
                        elif projection > source_size:
                            summary += "  ·  预计大于源文件 ↑"
                            tone = "negative"
                        else:
                            summary += "  ·  预计与源文件相近"
                    self._set_secondary_tone(tone)
                    self.secondary.set_full_text(summary)
                    self.secondary.setToolTip(
                        f"{summary}；源文件 {format_media_size(source_size)}。{audio_estimate_note}"
                    )
                    self.secondary.show()
                else:
                    self._set_secondary_tone("neutral")
                    self.secondary.set_full_text(
                        audio_estimate_note or "源文件时长未知，暂无法估算输出大小"
                    )
                    self.secondary.show()
            elif audio_estimate_note:
                self._set_secondary_tone("neutral")
                self.secondary.set_full_text(audio_estimate_note)
                self.secondary.setToolTip(audio_estimate_note)
                self.secondary.show()
            if math.isfinite(bitrate) and bitrate > 0:
                if audio_projection_bps is None and not audio_estimate_note:
                    self._set_secondary_tone("neutral")
                    summary = f"当前输出均码 {_bitrate(bitrate)}"
                    duration = task.media.duration_seconds
                    if duration and math.isfinite(duration):
                        projection = bitrate * duration / 8
                        if math.isfinite(projection):
                            summary += f"  ·  按当前速率外推 {format_media_size(projection)}"
                    now = time.monotonic()
                    if summary != self.secondary.full_text and (
                        not self.secondary.full_text
                        or now - self._last_secondary_update >= 0.75
                    ):
                        self.secondary.set_full_text(summary)
                        self.secondary.setToolTip(
                            summary
                            + "。当前均码由已生成文件大小和已转码时长计算；外推会随画面复杂度变化。"
                        )
                        self._last_secondary_update = now
                    if self.secondary.isHidden():
                        self.secondary.show()
        if self.currentIndex() != 0:
            self.setCurrentIndex(0)

    @staticmethod
    def _remaining(seconds: float | None) -> str:
        if seconds is None or not math.isfinite(seconds) or seconds < 0:
            return "未知"
        return _duration(seconds)

    def show_result(
        self, output: Path | None, message: str, *, error: bool = False
    ) -> None:
        """Emphasize the file name; keep the full path selectable and copyable."""
        if output is not None:
            self.result_name.set_full_text(output.name)
            self.location.setText(str(output))
            self.location.setCursorPosition(0)
            self.location.setToolTip(str(output))
            self.location_row.show()
            self.result_message.hide()
        else:
            self.result_name.set_full_text("无输出文件")
            self.location.clear()
            self.location_row.hide()
            self._set_result_tone("error" if error else "neutral")
            self.result_message.setText(message or "任务未生成输出文件")
            self.result_message.setToolTip(message)
            self.result_message.show()
        self.setCurrentIndex(1)
