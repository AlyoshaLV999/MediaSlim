"""Synchronized, seekable side-by-side playback for a source and its output."""

import math
from collections import deque
from pathlib import Path

from PySide6.QtCore import Qt, QTimer, QUrl, Signal
from PySide6.QtMultimedia import QAudioOutput, QMediaPlayer
from PySide6.QtMultimediaWidgets import QVideoWidget
from PySide6.QtWidgets import (
    QHBoxLayout, QLabel, QPushButton, QSlider, QSplitter, QVBoxLayout, QWidget,
)


SYNC_TOLERANCE_MS = 120
SYNC_INTERVAL_MS = 250


def _clock(milliseconds: int) -> str:
    seconds = max(0, milliseconds) // 1000
    hours, remainder = divmod(seconds, 3600)
    minutes, seconds = divmod(remainder, 60)
    return f"{hours:d}:{minutes:02d}:{seconds:02d}" if hours else f"{minutes:02d}:{seconds:02d}"


class ComparePanel(QWidget):
    """Keep two Qt media players on one timeline; report unsupported media visibly."""

    fullscreen_requested = Signal()

    def __init__(self) -> None:
        super().__init__()
        self.source_path: Path | None = None
        self.output_path: Path | None = None
        self.frame_interval_ms = 33
        self.duration_ms = 0
        self.dragging = False
        self.requested_position: int | None = None
        self.last_frame_start_us = -1
        self.last_frame_end_us = -1
        self.recent_frame_times: deque[int] = deque(maxlen=240)
        layout = QVBoxLayout(self)
        layout.setSpacing(8)
        title = QLabel("视频对比")
        title.setStyleSheet("font-size: 18px; font-weight: 650;")
        layout.addWidget(title)
        self.splitter = QSplitter(Qt.Orientation.Horizontal)
        self.source_player = QMediaPlayer(self)
        self.output_player = QMediaPlayer(self)
        self.source_audio = QAudioOutput(self)
        self.output_audio = QAudioOutput(self)
        self.output_audio.setMuted(True)
        self.source_player.setAudioOutput(self.source_audio)
        self.output_player.setAudioOutput(self.output_audio)
        self.source_video = self._video_pane("原视频", self.source_player)
        self.output_video = self._video_pane("转换后", self.output_player)
        layout.addWidget(self.splitter, 1)
        self.source_video.videoSink().videoFrameChanged.connect(self._source_frame)
        self.source_player.positionChanged.connect(self._position_changed)
        self.source_player.durationChanged.connect(self._durations_changed)
        self.output_player.durationChanged.connect(self._durations_changed)
        self.source_player.seekableChanged.connect(self._update_seek_controls)
        self.output_player.seekableChanged.connect(self._update_seek_controls)
        self.source_player.errorOccurred.connect(
            lambda error, message: self._playback_error("原视频", error, message)
        )
        self.output_player.errorOccurred.connect(
            lambda error, message: self._playback_error("转换后", error, message)
        )
        self.source_player.mediaStatusChanged.connect(self._media_status)

        self.slider = QSlider(Qt.Orientation.Horizontal)
        self.slider.setRange(0, 0)
        self.slider.sliderPressed.connect(self._start_drag)
        self.slider.sliderReleased.connect(self._finish_drag)
        self.slider.valueChanged.connect(self._preview_position)
        layout.addWidget(self.slider)
        controls = QHBoxLayout()
        controls.setSpacing(6)
        self.play_button = QPushButton("▶ 播放")
        self.previous_button = QPushButton("◀ 上一帧")
        self.next_button = QPushButton("下一帧 ▶")
        self.layout_button = QPushButton("上下布局")
        self.fullscreen_button = QPushButton("⛶ 全屏")
        self.time_label = QLabel("00:00 / 00:00")
        self.play_button.clicked.connect(self.toggle_play)
        self.play_button.setEnabled(False)
        self.previous_button.clicked.connect(lambda: self.step(-1))
        self.next_button.clicked.connect(lambda: self.step(1))
        self.layout_button.clicked.connect(self.toggle_layout)
        self.fullscreen_button.clicked.connect(self.fullscreen_requested.emit)
        for widget in (self.play_button, self.previous_button, self.next_button,
                       self.layout_button, self.fullscreen_button, self.time_label):
            controls.addWidget(widget)
        controls.addStretch()
        layout.addLayout(controls)
        self.status = QLabel("请从输出页选择“对比”。")
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        self.timer = QTimer(self)
        self.timer.setInterval(SYNC_INTERVAL_MS)
        self.timer.timeout.connect(self._synchronize)
        self._update_seek_controls()

    def _video_pane(self, heading: str, player: QMediaPlayer) -> QVideoWidget:
        host = QWidget()
        pane = QVBoxLayout(host)
        pane.setContentsMargins(0, 0, 0, 0)
        pane.setSpacing(4)
        pane.addWidget(QLabel(heading))
        video = QVideoWidget()
        video.setMinimumSize(180, 120)
        video.setStyleSheet("background: #101820;")
        player.setVideoOutput(video)
        pane.addWidget(video, 1)
        self.splitter.addWidget(host)
        return video

    def load_pair(self, source: Path, output: Path, fps: float | None = None) -> None:
        """Load a verified pair; only source audio is audible to avoid doubling."""
        self.clear()
        if (source == output or not source.is_file() or not output.is_file()):
            self.status.setText("源文件或输出文件不存在，无法对比。")
            return
        self.source_path, self.output_path = source, output
        self.frame_interval_ms = (max(1, round(1000 / fps)) if fps and
                                  math.isfinite(fps) and 0 < fps <= 240 else 33)
        self.source_player.setSource(QUrl.fromLocalFile(str(source)))
        self.output_player.setSource(QUrl.fromLocalFile(str(output)))
        self.status.setText(
            f"原视频：{source.name}　|　转换后：{output.name}。仅播放原视频音轨；逐帧定位依赖媒体后端。"
        )
        self.play_button.setEnabled(True)
        self._update_seek_controls()

    def clear(self) -> None:
        """Release both media handles when the comparison is replaced or closed."""
        self.pause()
        self.source_player.stop()
        self.output_player.stop()
        self.source_player.setSource(QUrl())
        self.output_player.setSource(QUrl())
        self.source_path = self.output_path = None
        self.duration_ms = 0
        self.requested_position = None
        self.last_frame_start_us = self.last_frame_end_us = -1
        self.recent_frame_times.clear()
        self.slider.setRange(0, 0)
        self.time_label.setText("00:00 / 00:00")
        self.play_button.setEnabled(False)
        self._update_seek_controls()

    def pause(self) -> None:
        self.source_player.pause()
        self.output_player.pause()
        self.timer.stop()
        self.play_button.setText("▶ 播放")

    def toggle_play(self) -> None:
        if not self.source_path or not self.output_path:
            return
        if self.source_player.playbackState() == QMediaPlayer.PlaybackState.PlayingState:
            self.pause()
        else:
            if self.duration_ms and self.source_player.position() >= self.duration_ms - 80:
                self.seek(0)
            self.output_player.setPosition(self.source_player.position())
            self.source_player.play()
            self.output_player.play()
            self.timer.start()
            self.play_button.setText("Ⅱ 暂停")

    def seek(self, position: int) -> None:
        """Seek both tracks to the same bounded millisecond timestamp."""
        if not self.source_path or not self.output_path:
            return
        upper = self.duration_ms or max(self.source_player.duration(), self.output_player.duration(), 0)
        target = max(0, min(int(position), upper))
        self.requested_position = target
        self.source_player.setPosition(target)
        self.output_player.setPosition(target)
        self._position_changed(target)

    def step(self, direction: int) -> None:
        """Pause and request the adjacent frame time, using decoded PTS when present."""
        if direction not in (-1, 1) or not self._can_seek():
            return
        self.pause()
        anchor = (self.requested_position if self.requested_position is not None
                  else self.source_player.position())
        if direction > 0:
            next_frame = ((self.last_frame_end_us + 999) // 1000
                          if self.last_frame_end_us >= 0 else 0)
            target = (next_frame if next_frame > anchor and
                      next_frame - anchor <= 2 * self.frame_interval_ms
                      else anchor + self.frame_interval_ms)
        else:
            recent = next((time for time in reversed(self.recent_frame_times)
                           if time < anchor - 1 and anchor - time <= 3 * self.frame_interval_ms), None)
            target = recent if recent is not None else anchor - self.frame_interval_ms
        self.seek(target)

    def toggle_layout(self) -> None:
        vertical = self.splitter.orientation() == Qt.Orientation.Horizontal
        self.splitter.setOrientation(Qt.Orientation.Vertical if vertical else Qt.Orientation.Horizontal)
        self.layout_button.setText("左右布局" if vertical else "上下布局")

    def _source_frame(self, frame) -> None:
        if frame.isValid():
            self.last_frame_start_us = frame.startTime()
            self.last_frame_end_us = frame.endTime()
            if self.last_frame_start_us >= 0:
                milliseconds = self.last_frame_start_us // 1000
                if not self.recent_frame_times or self.recent_frame_times[-1] != milliseconds:
                    self.recent_frame_times.append(milliseconds)

    def _can_seek(self) -> bool:
        return (self.source_path is not None and self.output_path is not None and
                self.source_player.isSeekable() and self.output_player.isSeekable())

    def _update_seek_controls(self, *_args) -> None:
        available = self._can_seek()
        self.slider.setEnabled(available)
        self.previous_button.setEnabled(available)
        self.next_button.setEnabled(available)

    def _durations_changed(self, *_args) -> None:
        durations = [player.duration() for player in (self.source_player, self.output_player)]
        self.duration_ms = min(durations) if all(value > 0 for value in durations) else 0
        self.slider.setMaximum(min(self.duration_ms, 2_147_483_647))
        self._position_changed(self.source_player.position())

    def _position_changed(self, position: int) -> None:
        if not self.dragging:
            self.slider.setValue(max(0, min(position, self.slider.maximum())))
            self.time_label.setText(f"{_clock(position)} / {_clock(self.duration_ms)}")
        if self.requested_position is not None and abs(position - self.requested_position) <= 5:
            self.requested_position = None

    def _start_drag(self) -> None:
        self.dragging = True

    def _preview_position(self, value: int) -> None:
        if self.dragging:
            self.time_label.setText(f"{_clock(value)} / {_clock(self.duration_ms)}")

    def _finish_drag(self) -> None:
        self.dragging = False
        self.seek(self.slider.value())

    def _synchronize(self) -> None:
        if not self.source_path or not self.output_path:
            self.timer.stop()
            return
        position = self.source_player.position()
        if self.duration_ms and position >= self.duration_ms - 80:
            self.pause()
            return
        if (self.source_player.playbackState() == QMediaPlayer.PlaybackState.PlayingState and
                self.output_player.isSeekable() and
                abs(self.output_player.position() - position) > SYNC_TOLERANCE_MS):
            self.output_player.setPosition(position)

    def _media_status(self, status: QMediaPlayer.MediaStatus) -> None:
        if status == QMediaPlayer.MediaStatus.EndOfMedia:
            self.pause()

    def _playback_error(self, side: str, error: QMediaPlayer.Error, message: str) -> None:
        if error != QMediaPlayer.Error.NoError:
            self.pause()
            self.status.setText(f"{side}播放失败：{message or '媒体后端不支持该文件或编码'}")

    def shutdown(self) -> None:
        self.clear()
