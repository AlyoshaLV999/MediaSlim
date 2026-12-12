"""Synchronized video and audio comparison of a source and its output."""

import logging
import math
from collections import deque
from pathlib import Path

from PySide6.QtCore import Qt, QThread, QTimer, QUrl, Signal
from PySide6.QtMultimedia import QAudioOutput, QMediaPlayer
from PySide6.QtMultimediaWidgets import QVideoWidget
from PySide6.QtWidgets import (
    QHBoxLayout,
    QLabel,
    QPushButton,
    QScrollBar,
    QSlider,
    QSplitter,
    QVBoxLayout,
    QWidget,
)

from mediaslim.audio.core import AUDIO_EXTENSIONS
from mediaslim.audio.visualization import (
    BAND_COUNT,
    FRAME_SAMPLES,
    SAMPLE_RATE,
    AnalysisCancelled,
    AudioAnalysis,
    AudioAnalyzer,
    spectral_difference,
)
from mediaslim.image.core import IMAGE_EXTENSIONS
from mediaslim.ui.compare.image import ImageCompareWidget
from mediaslim.ui.compare.plot import AudioPlot
from mediaslim.ui.components import EmptyState, FlowLayout, PageHeader
from mediaslim.ui.theme import apply_themed_icon, text_button, text_label

SYNC_TOLERANCE_MS = 120
SYNC_INTERVAL_MS = 250
DETAIL_MAX_SECONDS = 120.0
LOG = logging.getLogger(__name__)


def _clock(milliseconds: int) -> str:
    seconds = max(0, milliseconds) // 1000
    hours, remainder = divmod(seconds, 3600)
    minutes, seconds = divmod(remainder, 60)
    return f"{hours:d}:{minutes:02d}:{seconds:02d}" if hours else f"{minutes:02d}:{seconds:02d}"


class AudioAnalysisThread(QThread):
    """Decode sequentially in the background; cancellation kills the active FFmpeg."""

    ready = Signal(object, object)
    failed = Signal(str)
    progress = Signal(str)

    def __init__(
        self,
        source: Path,
        output: Path,
        region: tuple[float, float] | None = None,
        durations: tuple[float, float] | None = None,
    ) -> None:
        super().__init__()
        self.paths = (source, output)
        self.region = region
        self.durations = durations
        self.analyzer = AudioAnalyzer()

    def cancel(self) -> None:
        self.requestInterruption()
        self.analyzer.cancel()

    def run(self) -> None:
        try:
            results = []
            for index, path in enumerate(self.paths):
                if self.isInterruptionRequested():
                    return
                if self.region and self.durations and self.region[0] >= self.durations[index]:
                    results.append(AudioAnalysis(self.durations[index], ()))
                    continue
                if self.region is None:
                    self.progress.emit(f"正在分析：{path.name}")
                results.append(
                    self.analyzer.analyze(
                        path,
                        (
                            lambda seconds, name=path.name: self.progress.emit(
                                f"正在分析：{name}，已处理 {_clock(int(seconds * 1000))}"
                            )
                        )
                        if self.region is None
                        else None,
                        start_seconds=self.region[0] if self.region else 0.0,
                        duration_seconds=(
                            min(
                                self.region[1] - self.region[0],
                                self.durations[index] - self.region[0],
                            )
                            if self.region and self.durations
                            else None
                        ),
                    )
                )
            if not self.isInterruptionRequested():
                self.ready.emit(*results)
        except AnalysisCancelled:
            return
        except (OSError, RuntimeError, ValueError) as error:
            LOG.warning("Audio comparison analysis failed for %s: %s", self.paths, error)
            if not self.isInterruptionRequested():
                self.failed.emit(str(error))


class ComparePanel(QWidget):
    """Keep two Qt media players on one timeline; report unsupported media visibly."""

    fullscreen_requested = Signal()
    open_output_requested = Signal()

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
        self.is_audio = False
        self.is_image = False
        self._analysis_worker: AudioAnalysisThread | None = None
        self._detail_worker: AudioAnalysisThread | None = None
        self._analysis_workers: set[AudioAnalysisThread] = set()
        self._overview: tuple[AudioAnalysis, AudioAnalysis, AudioAnalysis] | None = None
        self._detail: tuple[AudioAnalysis, AudioAnalysis, AudioAnalysis] | None = None
        self._detail_region: tuple[float, float] | None = None
        self._scrub_position: float | None = None
        self._resume_after_scrub = False
        self._view_duration = 0.0
        self._view_start = 0.0
        self._view_span = 1.0
        self._follow_playhead = True

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 10, 16, 10)
        layout.setSpacing(8)
        self.header = PageHeader(
            "效果对比",
            "同步播放、逐帧定位、频谱差异与像素级放大对比源文件与转换结果。",
            compact=True,
        )
        self.title = self.header.title_label
        layout.addWidget(self.header)

        goto_output = text_button("前往输出管理", "primaryButton", "output")
        goto_output.clicked.connect(self.open_output_requested.emit)
        self.empty_state = EmptyState(
            "compare",
            "尚未选择对比文件",
            "从「输出管理」或「视频去重人工审核」中选择一组文件，即可在此同步对比效果。",
            [goto_output],
        )
        layout.addWidget(self.empty_state, 1)

        self.image_compare = ImageCompareWidget()
        self.image_compare.hide()
        layout.addWidget(self.image_compare, 1)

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
        self.splitter.hide()
        layout.addWidget(self.splitter, 1)

        self.audio_host = QWidget()
        audio_layout = QVBoxLayout(self.audio_host)
        audio_layout.setContentsMargins(0, 0, 0, 0)
        audio_layout.setSpacing(8)
        self.source_solo, self.source_plot = self._audio_track(audio_layout, "原音频")
        self.output_solo, self.output_plot = self._audio_track(audio_layout, "转换后")
        self.source_solo.clicked.connect(lambda: self._select_solo(True))
        self.output_solo.clicked.connect(lambda: self._select_solo(False))
        difference_row = QHBoxLayout()
        difference_row.setSpacing(8)
        difference_label = QLabel("频段差异\n绝对值 / dB")
        difference_label.setFixedWidth(136)
        difference_label.setToolTip("同一时间和频段的能量级差；越亮表示差异越大。不是音质评分。")
        difference_row.addWidget(difference_label)
        self.difference_plot = AudioPlot(difference=True)
        difference_row.addWidget(self.difference_plot, 1)
        audio_layout.addLayout(difference_row, 1)
        self.audio_scroll = QScrollBar(Qt.Orientation.Horizontal)
        self.audio_scroll.valueChanged.connect(self._scroll_audio)
        audio_layout.addWidget(self.audio_scroll)
        self.audio_host.hide()
        layout.addWidget(self.audio_host, 1)

        for plot in (self.source_plot, self.output_plot, self.difference_plot):
            plot.zoom_requested.connect(self._zoom_audio)
            plot.scrub_started.connect(self._begin_scrub)
            plot.seek_requested.connect(self._scrub_to)
            plot.scrub_finished.connect(self._end_scrub)
        self._detail_timer = QTimer(self)
        self._detail_timer.setSingleShot(True)
        self._detail_timer.setInterval(200)
        self._detail_timer.timeout.connect(self._request_detail)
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
        self.slider.setAccessibleName("对比播放进度条")
        self.slider.sliderPressed.connect(self._start_drag)
        self.slider.sliderReleased.connect(self._finish_drag)
        self.slider.valueChanged.connect(self._preview_position)
        self.slider.hide()
        layout.addWidget(self.slider)

        self.controls_host = QWidget()
        controls = FlowLayout(self.controls_host, margin=0, h_spacing=6, v_spacing=6)
        self.play_button = text_button("播放", "primaryButton", "play")
        self.previous_button = text_button("上一帧", icon_name="step_prev")
        self.next_button = text_button("下一帧", icon_name="step_next")
        self.layout_button = text_button("上下布局", icon_name="split")
        self.mode_button = text_button("显示频谱", icon_name="spectrum")
        self.mode_button.setToolTip("在音频波形和频谱之间切换；下方始终显示频段差异")
        self.mode_button.clicked.connect(self._toggle_audio_mode)
        self.mode_button.hide()
        self.fullscreen_button = text_button("全屏", icon_name="fullscreen")
        self.time_label = text_label("00:00 / 00:00", "muted")
        self.play_button.clicked.connect(self.toggle_play)
        self.play_button.setEnabled(False)
        self.previous_button.clicked.connect(lambda: self.step(-1))
        self.next_button.clicked.connect(lambda: self.step(1))
        self.layout_button.clicked.connect(self.toggle_layout)
        self.fullscreen_button.clicked.connect(self.fullscreen_requested.emit)
        for widget in (
            self.play_button,
            self.previous_button,
            self.next_button,
            self.layout_button,
            self.mode_button,
            self.fullscreen_button,
            self.time_label,
        ):
            controls.addWidget(widget)
        self.controls_host.hide()
        layout.addWidget(self.controls_host)

        self.status = text_label("", "muted", wrap=True)
        self.status.hide()
        layout.addWidget(self.status)
        self.timer = QTimer(self)
        self.timer.setInterval(SYNC_INTERVAL_MS)
        self.timer.timeout.connect(self._synchronize)
        self._update_seek_controls()

    def set_fullscreen_state(self, active: bool) -> None:
        """Update fullscreen toggle label and icon cleanly."""
        self.fullscreen_button.setText("退出全屏" if active else "全屏")
        apply_themed_icon(
            self.fullscreen_button,
            "close" if active else "fullscreen",
            size=18,
        )

    def _audio_track(self, layout: QVBoxLayout, heading: str) -> tuple[QPushButton, AudioPlot]:
        row = QHBoxLayout()
        row.setSpacing(8)
        label_box = QWidget()
        label_layout = QVBoxLayout(label_box)
        label_layout.setContentsMargins(0, 0, 0, 0)
        label_layout.setSpacing(4)
        label = QLabel(heading)
        label.setObjectName("source_audio_name" if heading == "原音频" else "output_audio_name")
        label.setWordWrap(True)
        label.setToolTip(heading)
        solo = text_button("S")
        solo.setCheckable(True)
        solo.setFixedWidth(40)
        solo.setToolTip(f"独奏{heading}；两个播放器仍使用同一时间轴")
        solo.setAccessibleName(f"独奏{heading}")
        label_layout.addWidget(label)
        label_layout.addWidget(solo, 0, Qt.AlignmentFlag.AlignLeft)
        row.addWidget(label_box)
        label_box.setFixedWidth(136)
        plot = AudioPlot()
        row.addWidget(plot, 1)
        layout.addLayout(row, 1)
        return solo, plot

    def _video_pane(self, heading: str, player: QMediaPlayer) -> QVideoWidget:
        host = QWidget()
        pane = QVBoxLayout(host)
        pane.setContentsMargins(0, 0, 0, 0)
        pane.setSpacing(4)
        pane.addWidget(text_label(heading, "sectionTitle"))
        video = QVideoWidget()
        video.setObjectName("mediaStage")
        video.setMinimumSize(140, 100)
        player.setVideoOutput(video)
        pane.addWidget(video, 1)
        self.splitter.addWidget(host)
        return video

    def set_status(self, message: str) -> None:
        """Display or clear the bottom comparison status line without leaving blank chrome."""
        self.status.setText(message)
        self.status.setVisible(bool(message))

    def load_pair(self, source: Path, output: Path, fps: float | None = None) -> None:
        """Load a verified pair; start audio analysis without blocking playback."""
        self.clear()
        if source == output or not source.is_file() or not output.is_file():
            self.set_status("源文件或输出文件不存在，无法对比。")
            return
        self.empty_state.hide()
        self.is_image = (
            source.suffix.lower() in IMAGE_EXTENSIONS
            and output.suffix.lower() in IMAGE_EXTENSIONS
        )
        if self.is_image:
            self.source_path, self.output_path = source, output
            self.splitter.hide()
            self.audio_host.hide()
            self.image_compare.show()
            self.image_compare.load_pair(source, output)
            self.slider.hide()
            self.controls_host.hide()
            self.status.hide()
            return
        self.image_compare.hide()
        self.slider.show()
        self.controls_host.show()
        self.status.show()
        self.is_audio = (
            source.suffix.lower() in AUDIO_EXTENSIONS
            and output.suffix.lower() in AUDIO_EXTENSIONS
        )
        self.splitter.setVisible(not self.is_audio)
        self.audio_host.setVisible(self.is_audio)
        self.mode_button.setVisible(self.is_audio)
        for button in (self.previous_button, self.next_button, self.layout_button):
            button.setVisible(not self.is_audio)
        self.source_path, self.output_path = source, output
        self.frame_interval_ms = (
            max(1, round(1000 / fps))
            if fps and math.isfinite(fps) and 0 < fps <= 240
            else 33
        )
        self.source_player.setSource(QUrl.fromLocalFile(str(source)))
        self.output_player.setSource(QUrl.fromLocalFile(str(output)))
        if self.is_audio:
            for name, path in (("source_audio_name", source), ("output_audio_name", output)):
                label = self.audio_host.findChild(QLabel, name)
                label.setText(path.name)
                label.setToolTip(str(path))
            self._select_solo(True)
            self.status.setText("正在提取波形与频谱… 拖动音轨上的游标定位，按 S 独奏，Ctrl + 滚轮缩放。")
            worker = AudioAnalysisThread(source, output)
            self._analysis_workers.add(worker)
            self._analysis_worker = worker
            worker.ready.connect(
                lambda original, converted, task=worker: self._audio_ready(
                    task, original, converted
                )
            )
            worker.failed.connect(
                lambda message, task=worker: self._audio_failed(task, message)
            )
            worker.progress.connect(
                lambda message, task=worker: self._audio_progress(task, message)
            )
            worker.finished.connect(lambda task=worker: self._analysis_finished(task))
            worker.start()
        else:
            self.status.setText(
                f"原视频：{source.name}　|　转换后：{output.name}。仅播放原视频音轨；逐帧定位依赖媒体后端。"
            )
        self.play_button.setEnabled(True)
        self._update_seek_controls()

    def _analysis_finished(self, worker: AudioAnalysisThread) -> None:
        self._analysis_workers.discard(worker)
        if self._analysis_worker is worker:
            self._analysis_worker = None
        if self._detail_worker is worker:
            self._detail_worker = None
        worker.deleteLater()

    def _audio_ready(
        self,
        worker: AudioAnalysisThread,
        source: AudioAnalysis,
        output: AudioAnalysis,
    ) -> None:
        if worker is not self._analysis_worker or not self.is_audio:
            return
        self._overview = source, output, spectral_difference(source, output)
        self._apply_audio_analysis()
        self._view_duration = max(source.duration, output.duration)
        self._view_start, self._view_span = 0.0, max(0.1, self._view_duration)
        self._update_audio_view()
        overlap = min(source.duration, output.duration)
        self.status.setText(
            f"已对齐分析 {overlap:.1f} 秒。差异热图：逐时间片比较 {BAND_COUNT} 个频段的绝对电平差；"
            "蓝绿较接近，暖色差异较大。不同长度的尾段没有可比样本。"
        )

    def _apply_audio_analysis(self) -> None:
        """Use detailed bins only while their decoded range covers the visible window."""
        end = self._view_start + self._view_span
        detail_covers = (
            self._detail is not None
            and self._detail_region is not None
            and self._detail_region[0] <= self._view_start + 0.001
            and self._detail_region[1] >= min(end, self._view_duration) - 0.001
        )
        for plot, analysis in zip(
            (self.source_plot, self.output_plot, self.difference_plot),
            self._detail if detail_covers else (self._overview or ()),
        ):
            plot.analysis = analysis
        self._update_audio_view()

    def _request_detail(self) -> None:
        """Decode the visible region at native frame resolution after zoom settles."""
        if not self._overview or not self.source_path or not self.output_path:
            return
        resolution = max(
            (item.end - item.start for analysis in self._overview[:2] for item in analysis.bins),
            default=0.0,
        )
        if (
            self._view_span > DETAIL_MAX_SECONDS
            or resolution <= FRAME_SAMPLES / SAMPLE_RATE * 1.5
            or resolution < self._view_span / max(1, self.source_plot.width()) * 2
        ):
            return
        end = min(self._view_duration, self._view_start + self._view_span)
        if (
            self._detail_region
            and self._detail_region[0] <= self._view_start + 0.001
            and self._detail_region[1] >= end - 0.001
        ):
            return
        if (
            self._detail_worker
            and self._detail_worker.region
            and self._detail_worker.region[0] <= self._view_start + 0.001
            and self._detail_worker.region[1] >= end - 0.001
        ):
            return
        padding = self._view_span * 0.25
        region = (
            max(0.0, self._view_start - padding),
            min(self._view_duration, end + padding),
        )
        if self._detail_worker:
            self._detail_worker.cancel()
        worker = AudioAnalysisThread(
            self.source_path,
            self.output_path,
            region,
            (self._overview[0].duration, self._overview[1].duration),
        )
        self._detail_worker = worker
        self._analysis_workers.add(worker)
        worker.ready.connect(
            lambda first, second, task=worker: self._detail_ready(task, first, second)
        )
        worker.failed.connect(
            lambda message, task=worker: self._detail_failed(task, message)
        )
        worker.finished.connect(lambda task=worker: self._analysis_finished(task))
        self.status.setText("正在细化当前音频窗口…播放与定位仍可使用。")
        worker.start()

    def _detail_ready(
        self,
        worker: AudioAnalysisThread,
        source: AudioAnalysis,
        output: AudioAnalysis,
    ) -> None:
        if worker is not self._detail_worker or not self.is_audio:
            return
        self._detail = source, output, spectral_difference(source, output)
        self._detail_region = worker.region
        self._apply_audio_analysis()
        self.status.setText(
            f"局部波形和 {BAND_COUNT} 频段频谱已更新；下方显示时间对齐的电平差。"
        )

    def _detail_failed(self, worker: AudioAnalysisThread, message: str) -> None:
        if worker is self._detail_worker:
            self.status.setText(f"局部精细分析失败，仍显示全局图像：{message}")

    def _audio_failed(self, worker: AudioAnalysisThread, message: str) -> None:
        if worker is self._analysis_worker:
            self.status.setText(f"音频图像分析失败：{message}；仍可使用统一播放控件对比。")

    def _audio_progress(self, worker: AudioAnalysisThread, message: str) -> None:
        if worker is self._analysis_worker:
            self.status.setText(message)

    def _select_solo(self, source: bool) -> None:
        """Exactly one track stays audible; both media players keep running."""
        self.source_solo.setChecked(source)
        self.output_solo.setChecked(not source)
        self.source_audio.setMuted(not source)
        self.output_audio.setMuted(source)

    def _toggle_audio_mode(self) -> None:
        spectrum = not self.source_plot.spectrum
        for plot in (self.source_plot, self.output_plot):
            plot.spectrum = spectrum
            plot.update()
        self.mode_button.setText("显示波形" if spectrum else "显示频谱")
        apply_themed_icon(
            self.mode_button,
            "waveform" if spectrum else "spectrum",
            size=18,
        )

    def _scroll_audio(self, position: int) -> None:
        self._follow_playhead = False
        self._view_start = position / 1000
        self._update_audio_view()
        self._apply_audio_analysis()
        self._detail_timer.start()

    def _zoom_audio(self, fraction: float, steps: float) -> None:
        if not self._view_duration:
            return
        self._follow_playhead = False
        anchor = self._view_start + fraction * self._view_span
        span = max(0.1, min(self._view_duration, self._view_span * 0.8**steps))
        self._view_span = span
        self._view_start = max(
            0.0, min(anchor - fraction * span, self._view_duration - span)
        )
        self._update_audio_view()
        self._apply_audio_analysis()
        self._detail_timer.start()

    def _begin_scrub(self) -> None:
        if not self.is_audio or not self._can_seek():
            return
        self._resume_after_scrub = (
            self.source_player.playbackState() == QMediaPlayer.PlaybackState.PlayingState
        )
        if self._resume_after_scrub:
            self.pause()
        self._scrub_position = self.source_player.position() / 1000

    def _scrub_to(self, seconds: float) -> None:
        if not self.is_audio or not self._can_seek() or self._scrub_position is None:
            return
        self._scrub_position = max(0.0, min(seconds, self.duration_ms / 1000))
        self.seek(round(self._scrub_position * 1000))
        self._update_audio_view()

    def _end_scrub(self) -> None:
        if self._scrub_position is None:
            return
        self._scrub_position = None
        if self._resume_after_scrub:
            self.toggle_play()
        self._resume_after_scrub = False

    def _update_audio_view(self) -> None:
        max_start = max(0, round((self._view_duration - self._view_span) * 1000))
        self.audio_scroll.blockSignals(True)
        self.audio_scroll.setRange(0, max_start)
        self.audio_scroll.setPageStep(max(1, round(self._view_span * 1000)))
        self.audio_scroll.setValue(min(max_start, round(self._view_start * 1000)))
        self.audio_scroll.blockSignals(False)
        for plot in (self.source_plot, self.output_plot, self.difference_plot):
            plot.set_timeline(
                self._view_start,
                self._view_span,
                self._scrub_position
                if self._scrub_position is not None
                else self.source_player.position() / 1000,
            )

    def clear(self) -> None:
        """Release both media handles when the comparison is replaced or closed."""
        self.pause()
        self.image_compare.clear()
        self.image_compare.hide()
        self.splitter.hide()
        self.audio_host.hide()
        self.slider.hide()
        self.controls_host.hide()
        self.empty_state.show()
        self.set_status("")
        if self._analysis_worker:
            self._analysis_worker.cancel()
            self._analysis_worker = None
        self._detail_timer.stop()
        if self._detail_worker:
            self._detail_worker.cancel()
            self._detail_worker = None
        self._overview = self._detail = self._detail_region = None
        self._scrub_position = None
        self._resume_after_scrub = False
        self.source_player.stop()
        self.output_player.stop()
        self.source_player.setSource(QUrl())
        self.output_player.setSource(QUrl())
        self.source_path = self.output_path = None
        self.duration_ms = 0
        self.requested_position = None
        self.last_frame_start_us = self.last_frame_end_us = -1
        self.recent_frame_times.clear()
        self.is_audio = False
        self.is_image = False
        self._view_duration = 0.0
        self._follow_playhead = True
        for plot in (self.source_plot, self.output_plot, self.difference_plot):
            plot.analysis = None
            plot.update()
        self._select_solo(True)
        self.slider.setRange(0, 0)
        self.time_label.setText("00:00 / 00:00")
        self.play_button.setEnabled(False)
        self._update_seek_controls()

    def pause(self) -> None:
        self.source_player.pause()
        self.output_player.pause()
        self.timer.stop()
        self.play_button.setText("播放")
        apply_themed_icon(self.play_button, "play", size=18)

    def toggle_play(self) -> None:
        if not self.source_path or not self.output_path:
            return
        if self.source_player.playbackState() == QMediaPlayer.PlaybackState.PlayingState:
            self.pause()
        else:
            if self.duration_ms and self.source_player.position() >= self.duration_ms - 80:
                self.seek(0)
            self._follow_playhead = True
            self.output_player.setPosition(self.source_player.position())
            self.source_player.play()
            self.output_player.play()
            self.timer.start()
            self.play_button.setText("暂停")
            apply_themed_icon(self.play_button, "pause", size=18)

    def seek(self, position: int) -> None:
        """Seek both tracks to the same bounded millisecond timestamp."""
        if not self.source_path or not self.output_path:
            return
        upper = self.duration_ms or max(
            self.source_player.duration(), self.output_player.duration(), 0
        )
        target = max(0, min(int(position), upper))
        self._follow_playhead = True
        self.requested_position = target
        self.source_player.setPosition(target)
        self.output_player.setPosition(target)
        self._position_changed(target)

    def step(self, direction: int) -> None:
        """Pause and request the adjacent frame time, using decoded PTS when present."""
        if direction not in (-1, 1) or not self._can_seek():
            return
        self.pause()
        anchor = (
            self.requested_position
            if self.requested_position is not None
            else self.source_player.position()
        )
        if direction > 0:
            next_frame = (
                (self.last_frame_end_us + 999) // 1000
                if self.last_frame_end_us >= 0
                else 0
            )
            target = (
                next_frame
                if next_frame > anchor and next_frame - anchor <= 2 * self.frame_interval_ms
                else anchor + self.frame_interval_ms
            )
        else:
            recent = next(
                (
                    time
                    for time in reversed(self.recent_frame_times)
                    if time < anchor - 1 and anchor - time <= 3 * self.frame_interval_ms
                ),
                None,
            )
            target = recent if recent is not None else anchor - self.frame_interval_ms
        self.seek(target)

    def toggle_layout(self) -> None:
        vertical = self.splitter.orientation() == Qt.Orientation.Horizontal
        self.splitter.setOrientation(
            Qt.Orientation.Vertical if vertical else Qt.Orientation.Horizontal
        )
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
        return (
            self.source_path is not None
            and self.output_path is not None
            and self.source_player.isSeekable()
            and self.output_player.isSeekable()
        )

    def _update_seek_controls(self, *_args) -> None:
        available = self._can_seek()
        self.slider.setEnabled(available)
        self.previous_button.setEnabled(available and not self.is_audio)
        self.next_button.setEnabled(available and not self.is_audio)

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
        if self.is_audio and self._view_duration and self._scrub_position is None:
            seconds = position / 1000
            if (
                self._follow_playhead
                and seconds > self._view_start + self._view_span
                and seconds <= self._view_duration
            ):
                self._view_start = min(
                    seconds - self._view_span * 0.1,
                    max(0.0, self._view_duration - self._view_span),
                )
                self._apply_audio_analysis()
                self._detail_timer.start()
            self._update_audio_view()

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
        if (
            self.source_player.playbackState() == QMediaPlayer.PlaybackState.PlayingState
            and self.output_player.isSeekable()
            and abs(self.output_player.position() - position) > SYNC_TOLERANCE_MS
        ):
            self.output_player.setPosition(position)

    def _media_status(self, status: QMediaPlayer.MediaStatus) -> None:
        if status == QMediaPlayer.MediaStatus.EndOfMedia:
            self.pause()

    def _playback_error(self, side: str, error: QMediaPlayer.Error, message: str) -> None:
        if error != QMediaPlayer.Error.NoError:
            self.pause()
            self.status.setText(f"{side}播放失败：{message or '媒体后端不支持该文件或编码'}")

    def shutdown(self) -> bool:
        self.clear()
        image_stopped = self.image_compare.shutdown()
        for worker in tuple(self._analysis_workers):
            worker.cancel()
        audio_stopped = True
        for worker in tuple(self._analysis_workers):
            if not worker.wait(12000):
                LOG.error("Audio analyzer failed to stop promptly for %s", worker.paths)
                audio_stopped = False
        return image_stopped and audio_stopped
