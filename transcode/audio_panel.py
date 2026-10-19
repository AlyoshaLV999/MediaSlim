"""Audio task page with asynchronous import, serial encoding and queue controls."""

import logging
import math
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from collections.abc import Callable
from uuid import uuid4

from PySide6.QtCore import QThread, Signal, Qt
from PySide6.QtWidgets import (
    QAbstractItemView, QButtonGroup, QCheckBox, QDoubleSpinBox, QFileDialog,
    QFrame, QGroupBox, QHBoxLayout, QHeaderView, QLabel, QPushButton,
    QScrollArea, QSizePolicy, QSpinBox, QTableWidget, QTableWidgetItem,
    QVBoxLayout, QWidget,
)

from .audio_core import (
    AUDIO_EXTENSIONS, AUDIO_FORMATS, FORMAT_BITRATES_KBPS, FORMAT_SAMPLE_RATES,
    LOSSY_BITRATES_KBPS, SAMPLE_RATES,
    AudioInfo, AudioOptions, audio_bitrate_bounds, audio_rate_error,
    archive_audio_output, collect_audio, effective_audio_bitrate_bps,
    probe_audio, transcode_audio,
)
from .core import TranscodeStuck, UserCancelled
from .media_info import format_media_size
from .parallel_controls import parallelism_controls
from .process import ProcessControl
from .queue_state import media_fields
from .resume import checkpoint_directory, checkpoint_progress, checkpoint_media_seconds
from .queue_outcome import QueueOutcomeWidget
from .video_cell import VideoCellDelegate


LOG = logging.getLogger(__name__)


def _value_style(value: int, low: int, middle: int, high: int,
                 *, input_field: bool = False, invalid: bool = False) -> str:
    """Map a numeric option to an AA-contrast low/typical/high color scale."""
    anchors = ((231, 246, 233), (46, 125, 50), (179, 38, 30))
    start, end, left, right = (
        (*anchors[:2], low, middle) if value <= middle
        else (*anchors[1:], middle, high)
    )
    fraction = max(0.0, min(1.0, (value - left) / (right - left)))
    rgb = tuple(round(a + (b - a) * fraction) for a, b in zip(start, end))
    background = "#{:02x}{:02x}{:02x}".format(*rgb)
    luminance = sum(weight * (part / 255 / 12.92 if part / 255 <= 0.04045
                              else ((part / 255 + 0.055) / 1.055) ** 2.4)
                    for weight, part in zip((0.2126, 0.7152, 0.0722), rgb))
    foreground = "#ffffff" if (1.05 / (luminance + 0.05)) >= 4.5 else "#000000"
    if input_field:
        border = "2px solid #b3261e" if invalid else "1px solid #526477"
        return (
            f"QSpinBox, QDoubleSpinBox {{ background: {background}; color: {foreground}; "
            f"border: {border}; border-radius: 4px; }}"
            "QSpinBox:disabled, QDoubleSpinBox:disabled { background: #e6e9ed; "
            "color: #526070; border: 1px solid #a2aab3; }"
            "QSpinBox:focus, QDoubleSpinBox:focus { border: 2px solid #20549a; }"
        )
    return (
        f"QPushButton {{ background: {background}; color: {foreground}; "
        "border: 1px solid #526477; padding: 2px 5px; min-height: 28px; }}"
        "QPushButton:checked { border: 3px solid #17212d; font-weight: 700; }"
        "QPushButton:hover { border: 2px solid #17212d; }"
        "QPushButton:pressed { background: #20549a; color: #ffffff; }"
        "QPushButton:focus { border: 2px solid #20549a; }"
        "QPushButton:disabled { background: #e6e9ed; color: #526070; "
        "border: 1px solid #a2aab3; }"
    )


def _scrolling_choices(buttons: list[QPushButton]) -> QScrollArea:
    """Keep preset choices in one horizontal row on narrow windows."""
    content = QWidget()
    row = QHBoxLayout(content)
    row.setContentsMargins(0, 0, 0, 0)
    row.setSpacing(4)
    for button in buttons:
        row.addWidget(button)
    content.resize(content.sizeHint())
    scroll = QScrollArea()
    scroll.setFrameShape(QFrame.Shape.NoFrame)
    scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
    scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
    scroll.setWidgetResizable(False)
    scroll.setFixedHeight(54)
    scroll.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
    scroll.setWidget(content)
    return scroll


@dataclass
class AudioTask:
    """A source file and its immutable encoding settings plus mutable queue state."""

    identifier: str
    source: Path
    options: AudioOptions
    media: AudioInfo
    auto_archive: bool = False
    status: str = "待开始"
    ready: bool = False
    progress: int = 0
    elapsed_seconds: float = 0.0
    remaining_seconds: float | None = None
    encode_speed: float = 0.0
    output_bitrate_bps: float = 0.0
    output: Path | None = None
    message: str = ""


class AudioImportThread(QThread):
    """Discover and probe audio files without blocking the GUI event loop."""

    item_found = Signal(object, object)
    error = Signal(str)

    def __init__(self, paths: list[Path], recursive: bool, options: AudioOptions) -> None:
        super().__init__()
        self.paths = paths
        self.recursive = recursive
        self.options = options

    def run(self) -> None:
        try:
            seen: set[Path] = set()
            for path in self.paths:
                for source in collect_audio(path, self.recursive, self.options.output_dir):
                    if self.isInterruptionRequested():
                        return
                    absolute = source.resolve()
                    if absolute in seen:
                        continue
                    seen.add(absolute)
                    self.item_found.emit(absolute, probe_audio(absolute))
        except OSError as error:
            LOG.warning("Audio import failed: %s", error)
            self.error.emit(f"音频导入失败：{error}")


class AudioWorker(QThread):
    """Own one FFmpeg process and send progress and completion to the UI thread."""

    progress_changed = Signal(str, int, float, float, float, float)
    state_changed = Signal(str, str)
    result_ready = Signal(str, str, object, str)

    def __init__(self, task: AudioTask) -> None:
        super().__init__()
        self.task = task
        self.control = ProcessControl(
            state_callback=lambda state: self.state_changed.emit(task.identifier, state)
        )

    def run(self) -> None:
        task = self.task
        output: Path | None = None
        initial_media_seconds = 0.0

        def progress(value: float | None, media_seconds: float, elapsed: float,
                     output_bitrate: float) -> None:
            processed = max(0.0, media_seconds - initial_media_seconds)
            speed = processed / elapsed if elapsed > 0 else 0.0
            duration = task.media.duration_seconds
            remaining = ((duration - media_seconds) / speed
                         if duration and duration > media_seconds and speed > 0 else -1.0)
            self.progress_changed.emit(
                task.identifier, -1 if value is None else int(value), elapsed,
                speed, remaining, output_bitrate,
            )

        try:
            initial_media_seconds = checkpoint_media_seconds("audio", task.identifier)
            source_stat = task.source.stat()
            output = transcode_audio(task.source, task.options, task.media, progress,
                                     self.control, checkpoint_id=task.identifier)
            if self.control.cancel_requested.is_set():
                status, message = "已停止", "转码已完成，但停止操作取消了归档；输出文件已保留"
            elif task.auto_archive:
                self.state_changed.emit(task.identifier, "archiving")
                status, output, message = archive_audio_output(
                    task.source, output, source_stat,
                )
            else:
                status, message = "已完成", "音频转码完成"
            self.result_ready.emit(task.identifier, status, output, message)
            LOG.info("Audio converted %s -> %s", task.source, output)
        except UserCancelled:
            self.result_ready.emit(task.identifier, "已停止", None, "任务已停止，已完成分段可在下次启动时续做")
        except (OSError, ValueError, RuntimeError, TranscodeStuck) as error:
            LOG.exception("Audio conversion failed: %s", task.source)
            self.result_ready.emit(task.identifier, "失败", output, str(error))


def audio_badges(info: AudioInfo) -> list[tuple[str, str]]:
    """Show the measured source properties, not the requested output settings."""
    badges: list[tuple[str, str]] = []
    if info.size_bytes is not None:
        badges.append((format_media_size(info.size_bytes), "#dcecfb"))
    if info.codec:
        badges.append((info.codec.upper(), "#e3f4e7"))
    if info.sample_rate:
        badges.append((f"{info.sample_rate / 1000:g} kHz", "#f1e9fc"))
    if info.bitrate_bps:
        prefix = "总 " if info.bitrate_is_total else ""
        badges.append((f"{prefix}{info.bitrate_bps / 1000:.0f} kbps", "#fff0d5"))
    if info.channels:
        badges.append((f"{info.channels} 声道", "#e2f3f4"))
    if info.duration_seconds and math.isfinite(info.duration_seconds):
        minutes, seconds = divmod(round(info.duration_seconds), 60)
        badges.append((f"{minutes}:{seconds:02d}", "#e9ebf5"))
    return badges


class AudioPanel(QWidget):
    """Provide a bounded audio queue with per-task encoding snapshots."""

    status_message = Signal(str)
    settings_changed = Signal()
    sources_changed = Signal()
    activity_changed = Signal()
    output_changed = Signal()
    queue_changed = Signal()

    def __init__(self, output_directory: Callable[[], Path]) -> None:
        super().__init__()
        self.output_directory = output_directory
        self.tasks: list[AudioTask] = []
        self.task_ids: set[Path] = set()
        self.importer: AudioImportThread | None = None
        self.import_error = ""
        self.active: dict[str, AudioWorker] = {}
        self._closing = False
        self.skip_matching_format_enabled = False
        layout = QVBoxLayout(self)
        layout.setContentsMargins(6, 2, 6, 2)
        layout.setSpacing(8)
        heading = QLabel("音频任务")
        heading.setStyleSheet("font-size: 18px; font-weight: 650;")
        layout.addWidget(heading)
        source_row = QHBoxLayout()
        self.add_files = QPushButton("＋ 添加音频")
        self.add_folder = QPushButton("＋ 添加目录")
        self.recursive = QCheckBox("包括子目录")
        self.skip_matching = QPushButton("跳过同格式")
        self.skip_matching.setCheckable(True)
        self.skip_matching.setToolTip("启用后跳过源编码与所选音频输出格式相同的任务。")
        self.auto_archive = QPushButton("自动归档")
        self.auto_archive.setCheckable(True)
        self.auto_archive.setToolTip(
            "加入队列时保存此选项；输出更小则替换源音频，"
            "否则删除转码结果并保留源音频。"
        )
        self.max_parallel_tasks = QSpinBox()
        self.max_parallel_tasks.setRange(1, 16)
        self.max_parallel_tasks.setValue(1)
        self.max_parallel_tasks.setToolTip("最多同时运行的音频转码任务；默认 1 个")
        self.max_parallel_tasks.setAccessibleName("音频任务最大并发数")
        source_row.addWidget(self.add_files)
        source_row.addWidget(self.add_folder)
        source_row.addWidget(self.recursive)
        source_row.addWidget(self.skip_matching)
        source_row.addWidget(self.auto_archive)
        source_row.addWidget(QLabel("最大并发数"))
        source_row.addWidget(parallelism_controls(self.max_parallel_tasks))
        source_row.addStretch()
        layout.addLayout(source_row)
        self.add_files.clicked.connect(self._choose_files)
        self.add_folder.clicked.connect(self._choose_folder)
        self.auto_archive.toggled.connect(lambda _checked: self.settings_changed.emit())
        self.skip_matching.toggled.connect(self._set_skip_matching_format)
        self.max_parallel_tasks.valueChanged.connect(self._parallelism_changed)

        settings = QGroupBox("音频输出参数 · 加入队列时生效")
        settings_layout = QVBoxLayout(settings)
        settings_layout.setSpacing(6)
        settings_layout.addWidget(QLabel("格式"))
        format_row = QHBoxLayout()
        format_row.setSpacing(6)
        self.format_group = QButtonGroup(self)
        self.format_buttons: dict[str, QPushButton] = {}
        for key, spec in AUDIO_FORMATS.items():
            button = QPushButton(spec.label)
            button.setCheckable(True)
            button.setProperty("format_key", key)
            self.format_group.addButton(button)
            self.format_buttons[key] = button
            format_row.addWidget(button)
        self.format_buttons["mp3"].setChecked(True)
        format_row.addStretch()
        settings_layout.addLayout(format_row)
        sample_row = QHBoxLayout()
        sample_row.setSpacing(6)
        sample_label = QLabel("采样频率\n低→常用→高")
        sample_label.setToolTip("色阶从低到高表示数值大小，不表示音质好坏；自动优先原采样")
        sample_row.addWidget(sample_label)
        self.sample_group = QButtonGroup(self)
        self.sample_auto = QPushButton("自动")
        self.sample_auto.setCheckable(True)
        self.sample_auto.setChecked(True)
        self.sample_auto.setToolTip("尽量保留源采样频率；编码器不支持时自动适配")
        self.sample_group.addButton(self.sample_auto)
        sample_row.addWidget(self.sample_auto)
        self.sample_buttons: dict[int, QPushButton] = {}
        for rate in SAMPLE_RATES:
            button = QPushButton(f"{rate / 1000:g}k")
            button.setCheckable(True)
            button.setToolTip(f"采样频率 {rate / 1000:g} kHz；色阶仅表示数值大小")
            button.setStyleSheet(_value_style(rate, 8000, 44100, 96000))
            self.sample_group.addButton(button)
            self.sample_buttons[rate] = button
        sample_row.addWidget(_scrolling_choices(list(self.sample_buttons.values())), 1)
        self.sample_custom_button = QPushButton("自定义")
        self.sample_custom_button.setCheckable(True)
        self.sample_group.addButton(self.sample_custom_button)
        sample_row.addWidget(self.sample_custom_button)
        self.sample_custom = QDoubleSpinBox()
        self.sample_custom.setRange(8, 96)
        self.sample_custom.setDecimals(3)
        self.sample_custom.setSingleStep(0.1)
        self.sample_custom.setValue(44.1)
        self.sample_custom.setSuffix(" kHz")
        self.sample_custom.setKeyboardTracking(False)
        self.sample_custom.setFixedWidth(110)
        self.sample_custom.setToolTip("自定义采样频率 8–96 kHz；仍需符合所选编码器的支持范围")
        sample_row.addWidget(self.sample_custom)
        settings_layout.addLayout(sample_row)

        bitrate_row = QHBoxLayout()
        bitrate_row.setSpacing(6)
        bitrate_label = QLabel("码率\n低→常用→高")
        bitrate_label.setToolTip("色阶从低到高表示目标码率大小；更高通常更大，不保证音质改善")
        bitrate_row.addWidget(bitrate_label)
        self.bitrate_group = QButtonGroup(self)
        self.bitrate_buttons: dict[int, QPushButton] = {}
        for rate in LOSSY_BITRATES_KBPS:
            button = QPushButton(str(rate))
            button.setCheckable(True)
            button.setToolTip(f"目标码率 {rate} kbps；较高码率通常产生较大文件")
            button.setStyleSheet(_value_style(rate, 16, 192, 512))
            self.bitrate_group.addButton(button)
            self.bitrate_buttons[rate] = button
        self.bitrate_buttons[192].setChecked(True)
        bitrate_row.addWidget(_scrolling_choices(list(self.bitrate_buttons.values())), 1)
        self.bitrate_custom_button = QPushButton("自定义")
        self.bitrate_custom_button.setCheckable(True)
        self.bitrate_group.addButton(self.bitrate_custom_button)
        bitrate_row.addWidget(self.bitrate_custom_button)
        self.bitrate_custom = QSpinBox()
        self.bitrate_custom.setRange(16, 512)
        self.bitrate_custom.setValue(192)
        self.bitrate_custom.setSuffix(" kbps")
        self.bitrate_custom.setKeyboardTracking(False)
        self.bitrate_custom.setFixedWidth(96)
        self.bitrate_custom.setToolTip("自定义目标码率；有效范围依输出格式与采样频率而变")
        bitrate_row.addWidget(self.bitrate_custom)
        settings_layout.addLayout(bitrate_row)
        self.format_group.buttonClicked.connect(self._format_changed)
        self.format_group.buttonClicked.connect(lambda _button: self.settings_changed.emit())
        self.sample_group.buttonClicked.connect(self._format_changed)
        self.sample_group.buttonClicked.connect(lambda _button: self.settings_changed.emit())
        self.bitrate_group.buttonClicked.connect(lambda _button: self.settings_changed.emit())
        self.sample_custom.valueChanged.connect(self._custom_sample_changed)
        self.bitrate_custom.valueChanged.connect(self._custom_bitrate_changed)
        layout.addWidget(settings)

        self.table = QTableWidget(0, 5)
        self.table.setHorizontalHeaderLabels(["序号", "音频 · 源信息", "状态", "进度 / 结果位置", "操作"])
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.verticalHeader().setVisible(False)
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Fixed)
        self.table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        self.table.horizontalHeader().setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
        self.table.horizontalHeader().setSectionResizeMode(4, QHeaderView.ResizeMode.Fixed)
        self.table.setColumnWidth(0, 52)
        self.table.setColumnWidth(2, 94)
        self.table.setColumnWidth(4, 48)
        self.table.setItemDelegateForColumn(1, VideoCellDelegate(self.table))
        self.table.itemSelectionChanged.connect(self._refresh_actions)
        layout.addWidget(self.table, 1)
        actions = QHBoxLayout()
        self.start_one = QPushButton("▶ 开始")
        self.pause_one = QPushButton("Ⅱ 暂停")
        self.stop_one = QPushButton("■ 停止")
        self.start_all = QPushButton("▶ 全部开始")
        self.pause_all = QPushButton("Ⅱ 全部暂停")
        self.remove_all = QPushButton("移除全部")
        for button in (self.start_one, self.pause_one, self.stop_one,
                       self.start_all, self.pause_all, self.remove_all):
            actions.addWidget(button)
        actions.addStretch()
        layout.addLayout(actions)
        self.start_one.clicked.connect(lambda: self._start(self._selected()))
        self.start_all.clicked.connect(lambda: self._start(self.tasks))
        self.pause_one.clicked.connect(lambda: self._pause(self._selected()))
        self.pause_all.clicked.connect(lambda: self._pause(self.tasks))
        self.stop_one.clicked.connect(lambda: self._stop(self._selected()))
        self.remove_all.clicked.connect(self._remove_all)
        self._format_changed()
        self._refresh_actions()

    def restore_settings(self, values: dict[str, object]) -> None:
        """Restore optional audio preferences without altering old video settings."""
        key = values.get("audio_format")
        self.auto_archive.setChecked(values.get("audio_archive_behavior") == "replace_smaller"
                                     and values.get("audio_auto_archive") is True)
        self.skip_matching.setChecked(values.get("audio_skip_matching_format", False) is True)
        parallelism = values.get("audio_max_parallel_tasks", 1)
        self.max_parallel_tasks.setValue(
            parallelism if isinstance(parallelism, int) and not isinstance(parallelism, bool) else 1
        )
        if isinstance(key, str) and key in self.format_buttons:
            self.format_buttons[key].setChecked(True)
        sample = values.get("audio_sample_rate")
        if isinstance(sample, int) and not isinstance(sample, bool):
            if sample in self.sample_buttons:
                self.sample_buttons[sample].setChecked(True)
            elif 8000 <= sample <= 96000:
                self.sample_custom.setValue(sample / 1000)
                self.sample_custom_button.setChecked(True)
        bitrate = values.get("audio_bitrate_kbps")
        if isinstance(bitrate, int) and not isinstance(bitrate, bool):
            if bitrate in self.bitrate_buttons:
                self.bitrate_buttons[bitrate].setChecked(True)
            elif 16 <= bitrate <= 512:
                self.bitrate_custom.setValue(bitrate)
                self.bitrate_custom_button.setChecked(True)
        self._format_changed()

    def settings(self) -> dict[str, object]:
        """Return only preferences; queue entries already own their snapshots."""
        return {
            "audio_auto_archive": self.auto_archive.isChecked(),
            "audio_archive_behavior": "replace_smaller",
            "audio_skip_matching_format": self.skip_matching.isChecked(),
            "audio_max_parallel_tasks": self.max_parallel_tasks.value(),
            "audio_format": self._format_key(),
            "audio_sample_rate": self._selected_sample_rate(),
            "audio_bitrate_kbps": self._selected_bitrate(),
        }

    def _format_key(self) -> str:
        """Return the selected format key shared by UI settings and encoding."""
        button = self.format_group.checkedButton()
        return str(button.property("format_key")) if button else "mp3"

    def _selected_sample_rate(self) -> int | None:
        button = self.sample_group.checkedButton()
        if button is self.sample_custom_button:
            return round(self.sample_custom.value() * 1000)
        return next((rate for rate, choice in self.sample_buttons.items()
                     if choice is button), None)

    def _selected_bitrate(self) -> int | None:
        if not AUDIO_FORMATS[self._format_key()].lossy:
            return None
        button = self.bitrate_group.checkedButton()
        if button is self.bitrate_custom_button:
            return self.bitrate_custom.value()
        return next((rate for rate, choice in self.bitrate_buttons.items()
                     if choice is button), 192)

    def _custom_sample_changed(self, _value: float) -> None:
        self.sample_custom_button.setChecked(True)
        self._format_changed()
        self.settings_changed.emit()

    def _custom_bitrate_changed(self, _value: int) -> None:
        if AUDIO_FORMATS[self._format_key()].lossy:
            self.bitrate_custom_button.setChecked(True)
            self._format_changed()
            self.settings_changed.emit()

    def _format_changed(self, *_args: object) -> None:
        key = self._format_key()
        lossy = AUDIO_FORMATS[key].lossy
        allowed_samples = FORMAT_SAMPLE_RATES.get(key)
        allowed_bitrates = FORMAT_BITRATES_KBPS.get(key, LOSSY_BITRATES_KBPS)
        for rate, button in self.sample_buttons.items():
            button.setEnabled(allowed_samples is None or rate in allowed_samples)
        self.sample_custom_button.setEnabled(key != "opus")
        selected_sample = self.sample_group.checkedButton()
        if (selected_sample is self.sample_custom_button and key == "opus") or (
            selected_sample in self.sample_buttons.values() and not selected_sample.isEnabled()
        ):
            self.sample_auto.setChecked(True)
        self.sample_custom.setEnabled(self.sample_custom_button.isChecked())
        sample_rate = self._selected_sample_rate()
        sample_invalid = (sample_rate is not None and
                          (not 8000 <= sample_rate <= 96000 or
                           (allowed_samples is not None and sample_rate not in allowed_samples)))
        self.sample_custom.setStyleSheet(
            _value_style(sample_rate or 44100, 8000, 44100, 96000,
                         input_field=True, invalid=sample_invalid)
        )
        if sample_invalid:
            self.sample_custom.setToolTip(
                f"{AUDIO_FORMATS[key].label} 不支持 {sample_rate / 1000:g} kHz；请选择有效采样频率"
            )
        else:
            self.sample_custom.setToolTip("自定义采样频率；色阶只表示数值，不能恢复源文件的高频细节")

        self.bitrate_custom_button.setEnabled(lossy)
        if lossy:
            lower, upper = audio_bitrate_bounds(key)
            self.bitrate_custom.blockSignals(True)
            try:
                self.bitrate_custom.setRange(lower, upper)
            finally:
                self.bitrate_custom.blockSignals(False)
        for rate, button in self.bitrate_buttons.items():
            button.setEnabled(lossy and rate in allowed_bitrates and
                              audio_rate_error(key, sample_rate if not sample_invalid else None, rate) is None)
        if lossy:
            selected_bitrate = self.bitrate_group.checkedButton()
            if selected_bitrate in self.bitrate_buttons.values() and not selected_bitrate.isEnabled():
                valid = [rate for rate, button in self.bitrate_buttons.items() if button.isEnabled()]
                fallback = max((rate for rate in valid if rate <= self._selected_bitrate()),
                               default=valid[0])
                self.bitrate_buttons[fallback].setChecked(True)
        self.bitrate_custom.setEnabled(lossy and self.bitrate_custom_button.isChecked())
        self.bitrate_custom.setStyleSheet(
            _value_style(self.bitrate_custom.value(), 16, 192, 512, input_field=True)
        )
        self.bitrate_custom.setToolTip(
            "无损格式不使用目标码率" if not lossy else
            f"可用范围 {audio_bitrate_bounds(key)[0]}–"
            f"{audio_bitrate_bounds(key)[1]} kbps；较高通常更大"
        )

    def _options(self) -> AudioOptions:
        key = self._format_key()
        options = AudioOptions(
            key, self._selected_sample_rate(), self._selected_bitrate(),
            self.output_directory(),
        )
        options.validate()
        return options

    def _choose_files(self) -> None:
        filters = ("音频文件 (" + " ".join(f"*{extension}" for extension in sorted(AUDIO_EXTENSIONS))
                   + ");;所有文件 (*)")
        files, _ = QFileDialog.getOpenFileNames(self, "添加音频", "", filters)
        if files:
            self._import([Path(name) for name in files])

    def _choose_folder(self) -> None:
        folder = QFileDialog.getExistingDirectory(self, "添加音频目录")
        if folder:
            self._import([Path(folder)])

    def _import(self, paths: list[Path]) -> None:
        if self.importer:
            return
        try:
            options = self._options()
        except (ValueError, OSError) as error:
            self.status_message.emit(str(error))
            return
        self.add_files.setEnabled(False)
        self.add_folder.setEnabled(False)
        self.import_error = ""
        worker = AudioImportThread(paths, self.recursive.isChecked(), options)
        self.importer = worker
        auto_archive = self.auto_archive.isChecked()
        worker.item_found.connect(
            lambda path, info: self._add_task(path, info, options, auto_archive)
        )
        worker.error.connect(self._import_error)
        worker.finished.connect(lambda: self._import_finished(worker))
        worker.start()
        self.status_message.emit("正在扫描并读取音频信息…")

    def _import_finished(self, worker: AudioImportThread) -> None:
        if self.importer is worker:
            self.importer = None
        worker.deleteLater()
        self.add_files.setEnabled(True)
        self.add_folder.setEnabled(True)
        self.status_message.emit(self.import_error or f"音频队列：{len(self.tasks)} 个文件")

    def _import_error(self, message: str) -> None:
        self.import_error = message
        self.status_message.emit(message)

    def _add_task(self, path: Path, info: AudioInfo, options: AudioOptions,
                  auto_archive: bool) -> None:
        if path in self.task_ids:
            return
        task = AudioTask(uuid4().hex, path, options, info, auto_archive)
        self._insert_task(task)
        if self.skip_matching_format_enabled and self._can_skip_format(task):
            self._skip_matching_tasks([task])

    def _insert_task(self, task: AudioTask) -> None:
        """Paint an imported or restored task without changing its saved settings."""
        path, info = task.source, task.media
        self.task_ids.add(path)
        self.tasks.append(task)
        self.sources_changed.emit()
        row = self.table.rowCount()
        self.table.insertRow(row)
        self.table.setRowHeight(row, 104)
        number = QTableWidgetItem(str(row + 1))
        number.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
        self.table.setItem(row, 0, number)
        title = QTableWidgetItem(path.name)
        badges = audio_badges(info)
        title.setData(Qt.ItemDataRole.UserRole, badges)
        title.setToolTip("\n".join([str(path), *(text for text, _ in badges)]))
        self.table.setItem(row, 1, title)
        self.table.setItem(row, 2, QTableWidgetItem())
        self.table.setCellWidget(row, 3, QueueOutcomeWidget())
        remove = QPushButton("×")
        remove.setAccessibleName(f"从音频队列移除 {path.name}")
        remove.setToolTip("从队列移除，不删除源文件或输出文件")
        remove.clicked.connect(lambda _checked=False, item=task: self._remove_task(item))
        self.table.setCellWidget(row, 4, remove)
        self._update_row(task)

    def export_queue(self) -> list[dict]:
        """Return task snapshots; active processes are intentionally excluded."""
        return [asdict(task) for task in self.tasks]

    def restore_queue(self, records: list[dict]) -> None:
        """Restore idle rows, keeping interrupted work paused until the user starts it."""
        for record in records:
            try:
                if not isinstance(record, dict):
                    raise ValueError("任务记录不是对象")
                identifier = record["identifier"]
                checkpoint_directory("audio", identifier)
                source = Path(record["source"])
                options_data = record["options"]
                if not isinstance(options_data, dict) or not isinstance(options_data.get("output_dir"), str):
                    raise ValueError("音频参数无效")
                options = AudioOptions(options_data["format_key"], options_data.get("sample_rate"),
                                       options_data.get("bitrate_kbps"), Path(options_data["output_dir"]))
                options.validate()
                if source in self.task_ids:
                    continue
                status = record.get("status")
                if status in {"已归档", "已跳过"}:
                    continue
                if status not in {"待开始", "已暂停", "失败", "已停止", "已完成", "已归档", "已跳过", "输出已删除"}:
                    status = "已暂停"
                saved_progress = checkpoint_progress("audio", identifier)
                if status in {"失败", "已停止"} and saved_progress:
                    status = "已暂停"
                output = record.get("output")
                task = AudioTask(
                    identifier, source, options, AudioInfo(**media_fields(record.get("media"), AudioInfo)),
                    auto_archive=record.get("auto_archive") is True, status=status,
                    progress=max(0, min(100, int(record.get("progress", 0)))),
                    output=Path(output) if isinstance(output, str) and output else None,
                    message=str(record.get("message") or ""),
                )
                if status in {"已暂停", "失败", "已停止"}:
                    task.progress = saved_progress
                self._insert_task(task)
            except (KeyError, TypeError, ValueError, OSError) as error:
                LOG.warning("Skipping invalid saved audio task: %s", error)

    def _selected(self) -> list[AudioTask]:
        return [self.tasks[index.row()] for index in self.table.selectionModel().selectedRows()]

    def _update_row(self, task: AudioTask) -> None:
        row = self.tasks.index(task)
        item = self.table.item(row, 2)
        item.setText(task.status)
        item.setToolTip(task.message or task.status)
        outcome = self.table.cellWidget(row, 3)
        assert isinstance(outcome, QueueOutcomeWidget)
        if task.status in {"已完成", "已归档", "已跳过", "失败", "已停止", "输出已删除"}:
            outcome.show_result(task.output, task.message)
        else:
            fmt = AUDIO_FORMATS[task.options.format_key]
            if fmt.lossy:
                rate = effective_audio_bitrate_bps(task.options, task.media)
                note = "根据实际采用的目标码率估算；封装和可变码率会使最终大小不同"
            elif task.options.format_key == "wav":
                sample_rate = task.options.sample_rate or task.media.sample_rate
                rate = (sample_rate * task.media.channels * 16
                        if sample_rate and task.media.channels else None)
                note = "按 16 位 PCM 数据估算，另有少量文件头开销" if rate else "源采样频率或声道数未知，暂无法估算输出大小"
            else:
                rate = None
                note = "FLAC 大小取决于音频内容，编码完成前无法可靠估算"
            outcome.show_progress(task, audio_projection_bps=rate, audio_estimate_note=note)
        remove = self.table.cellWidget(row, 4)
        if isinstance(remove, QPushButton):
            remove.setEnabled(task.identifier not in self.active)
        self._refresh_actions()
        self.queue_changed.emit()

    def _refresh_actions(self) -> None:
        selected = self._selected()
        resumable = {"待开始", "已暂停", "暂停中", "失败", "已停止", "输出已删除"}
        pauseable = {"待开始", "正在排队", "运行中"}
        self.start_one.setEnabled(any(task.status in resumable for task in selected))
        self.pause_one.setEnabled(any(task.status in pauseable for task in selected))
        self.stop_one.setEnabled(any(task.status not in {"已完成", "已归档", "已跳过", "失败",
                                                         "已停止", "输出已删除", "归档中"}
                                     for task in selected))
        self.start_all.setEnabled(any(task.status in resumable for task in self.tasks))
        self.pause_all.setEnabled(any(task.status in pauseable for task in self.tasks))
        self.remove_all.setEnabled(any(task.identifier not in self.active for task in self.tasks))

    def _is_same_format(self, task: AudioTask) -> bool:
        target_codecs = {
            "mp3": {"mp3"}, "opus": {"opus"}, "ogg": {"vorbis"},
            "aac": {"aac"}, "flac": {"flac"}, "wav": {"pcm_s16le"},
        }
        source_codec = (task.media.codec or "").strip().lower()
        return source_codec in target_codecs.get(task.options.format_key, set())

    def _can_skip_format(self, task: AudioTask) -> bool:
        return (task.status in {"待开始", "正在排队", "已暂停"} and
                task.identifier not in self.active and
                self._is_same_format(task))

    def _skip_matching_tasks(self, candidates: list[AudioTask]) -> int:
        skipped = 0
        for task in list(candidates):
            if not self._can_skip_format(task):
                continue
            task.ready = False
            task.status = "已跳过"
            task.message = f"源编码 {task.media.codec} 与目标音频格式相同，按设置跳过"
            self._update_row(task)
            self._remove_task(task)
            skipped += 1
        if skipped:
            self.status_message.emit(f"已跳过 {skipped} 个与目标格式相同的音频任务")
        return skipped

    def _set_skip_matching_format(self, enabled: bool) -> None:
        self.skip_matching_format_enabled = enabled
        self.settings_changed.emit()
        if enabled:
            self._skip_matching_tasks(self._selected() or self.tasks)
            self._schedule()

    def _parallelism_changed(self, _value: int) -> None:
        self.settings_changed.emit()
        self._schedule()

    def _remove_task(self, task: AudioTask) -> bool:
        """Drop a non-running row only; files on disk remain untouched."""
        if task.identifier in self.active:
            self.status_message.emit("当前音频任务运行时不能移除，请先停止")
            return False
        try:
            row = self.tasks.index(task)
        except ValueError:
            return False
        self.table.removeRow(row)
        self.tasks.pop(row)
        self.task_ids.discard(task.source)
        for following in range(row, self.table.rowCount()):
            self.table.item(following, 0).setText(str(following + 1))
        self.sources_changed.emit()
        self._refresh_actions()
        self.queue_changed.emit()
        return True

    def _remove_all(self) -> None:
        removed = sum(self._remove_task(task) for task in reversed(self.tasks[:]))
        self.status_message.emit(f"已从音频队列移除 {removed} 个条目")

    def _start(self, tasks: list[AudioTask]) -> None:
        for task in list(tasks):
            if task.status not in {"待开始", "已暂停", "暂停中", "失败", "已停止", "输出已删除"}:
                continue
            if self.skip_matching_format_enabled and self._can_skip_format(task):
                self._skip_matching_tasks([task])
                continue
            worker = self.active.get(task.identifier)
            if worker:
                worker.control.resume()
                task.status = "运行中"
            else:
                task.ready = True
                task.status = "正在排队"
                task.progress = checkpoint_progress("audio", task.identifier)
                task.elapsed_seconds = 0.0
                task.remaining_seconds = None
                task.encode_speed = 0.0
                task.output_bitrate_bps = 0.0
                task.output = None
                task.message = ""
            self._update_row(task)
        self._schedule()

    def _pause(self, tasks: list[AudioTask]) -> None:
        for task in list(tasks):
            worker = self.active.get(task.identifier)
            if worker and task.status == "运行中":
                worker.control.pause()
                task.status = "暂停中"
            elif task.status in {"待开始", "正在排队"}:
                task.ready = False
                task.status = "已暂停"
            self._update_row(task)

    def _stop(self, tasks: list[AudioTask]) -> None:
        for task in list(tasks):
            worker = self.active.get(task.identifier)
            if worker:
                worker.control.cancel()
                task.status = "正在停止"
            elif task.status not in {"已完成", "已归档", "已跳过", "失败", "已停止", "输出已删除"}:
                task.ready = False
                task.status = "已停止"
                task.message = "任务已停止"
            self._update_row(task)

    def _schedule(self) -> None:
        if self._closing:
            return
        while len(self.active) < self.max_parallel_tasks.value():
            task = next((item for item in self.tasks
                         if item.ready and item.status == "正在排队"), None)
            if not task:
                break
            task.ready = False
            task.status = "运行中"
            self._update_row(task)
            worker = AudioWorker(task)
            self.active[task.identifier] = worker
            self.activity_changed.emit()
            worker.progress_changed.connect(self._progress)
            worker.state_changed.connect(self._state)
            worker.result_ready.connect(self._result)
            worker.finished.connect(self._worker_finished)
            worker.start()
        self._refresh_actions()

    def _progress(self, identifier: str, percent: int, elapsed: float,
                  speed: float, remaining: float, bitrate: float) -> None:
        task = next((item for item in self.tasks if item.identifier == identifier), None)
        if task:
            if percent >= 0:
                task.progress = max(0, min(percent, 100))
            task.elapsed_seconds = elapsed
            task.encode_speed = speed
            task.remaining_seconds = remaining if remaining >= 0 else None
            task.output_bitrate_bps = bitrate
            self._update_row(task)

    def _state(self, identifier: str, state: str) -> None:
        task = next((item for item in self.tasks if item.identifier == identifier), None)
        if task and task.status != "正在停止":
            task.status = {"paused": "已暂停", "running": "运行中",
                           "archiving": "归档中"}.get(state, task.status)
            self._update_row(task)

    def _result(self, identifier: str, status: str, output: Path | None, message: str) -> None:
        task = next((item for item in self.tasks if item.identifier == identifier), None)
        if not task:
            return
        task.status = status
        task.output = output
        task.message = message
        if status in {"已完成", "已归档", "已跳过"}:
            task.progress = 100
        self._update_row(task)
        self.output_changed.emit()
        self.status_message.emit(f"{task.source.name}：{status} — {message}")

    def output_deleted(self, path: Path) -> None:
        """Reflect deletion from the shared output browser in completed queue rows."""
        for task in self.tasks:
            if task.output == path:
                task.output = None
                task.status = "输出已删除"
                task.message = "输出文件已从输出目录删除"
                self._update_row(task)

    def _worker_finished(self) -> None:
        worker = self.sender()
        if not isinstance(worker, AudioWorker):
            return
        if self.active.get(worker.task.identifier) is worker:
            del self.active[worker.task.identifier]
        worker.deleteLater()
        if worker.task.status in {"已归档", "已跳过"}:
            self._remove_task(worker.task)
        if not self.active:
            self.activity_changed.emit()
        self._schedule()

    def shutdown(self) -> bool:
        """Stop owned workers while preserving committed segments for the next run."""
        self._closing = True
        workers = list(self.active.values())
        for worker in workers:
            worker.control.cancel()
        deadline = time.monotonic() + 15
        for worker in workers:
            timeout_ms = max(0, int((deadline - time.monotonic()) * 1000))
            if not worker.wait(timeout_ms):
                self._closing = False
                return False
        if self.importer:
            self.importer.requestInterruption()
            if not self.importer.wait(12000):
                self._closing = False
                return False
        return True
