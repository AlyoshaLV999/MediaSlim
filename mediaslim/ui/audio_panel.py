"""Audio task page with asynchronous import, serial encoding and queue controls."""

import logging
import math
import time
from collections.abc import Callable
from dataclasses import asdict
from pathlib import Path
from uuid import uuid4

from PySide6.QtCore import QPoint, Qt, QUrl, Signal
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QDoubleSpinBox,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QMenu,
    QPushButton,
    QSpinBox,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from mediaslim.audio.core import (
    AUDIO_EXTENSIONS,
    AUDIO_FORMATS,
    FORMAT_BITRATES_KBPS,
    FORMAT_SAMPLE_RATES,
    LOSSY_BITRATES_KBPS,
    SAMPLE_RATES,
    AudioInfo,
    AudioOptions,
    audio_bitrate_bounds,
    audio_rate_error,
    effective_audio_bitrate_bps,
)
from mediaslim.audio.tasks import AudioImportThread, AudioTask, AudioWorker
from mediaslim.media.info import format_media_size
from mediaslim.queue.state import media_fields
from mediaslim.ui.components import (
    EmptyState,
    FlowLayout,
    PageHeader,
    SegmentedControl,
    SurfaceCard,
    attach_table_empty_state,
    confirm_destructive,
    enable_file_drop,
    remove_row_button,
    setup_interactive_table,
)
from mediaslim.ui.parallel_controls import parallelism_controls
from mediaslim.ui.queue_outcome import QueueOutcomeWidget
from mediaslim.ui.theme import repolish, text_button, text_label
from mediaslim.ui.video_cell import VideoCellDelegate, row_height_for_font
from mediaslim.video.resume import (
    checkpoint_directory,
    checkpoint_media_seconds,
    checkpoint_progress,
    discard_checkpoint,
)

LOG = logging.getLogger(__name__)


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
        layout.setContentsMargins(16, 10, 16, 10)
        layout.setSpacing(4)

        layout.addWidget(
            PageHeader(
                "音频转码",
                "支持 MP3、AAC、Opus、Ogg、FLAC 与 WAV，按输出预估大小并与源文件自动对比归档。",
                compact=True,
            )
        )

        source_row = FlowLayout(h_spacing=8, v_spacing=4)
        self.add_files = text_button("添加音频", icon_name="add")
        self.add_folder = text_button("添加目录", icon_name="folder")
        self.recursive = QCheckBox("包括子目录")
        self.recursive.setCursor(Qt.CursorShape.PointingHandCursor)
        self.skip_matching = QCheckBox("跳过同格式")
        self.skip_matching.setCursor(Qt.CursorShape.PointingHandCursor)
        self.skip_matching.setToolTip("启用后跳过源编码与所选音频输出格式相同的任务。")
        self.auto_archive = QCheckBox("自动归档")
        self.auto_archive.setCursor(Qt.CursorShape.PointingHandCursor)
        self.auto_archive.setToolTip(
            "任务启动时读取此选项；输出更小则替换源音频，"
            "否则删除转码结果并保留源音频。"
        )
        self.max_parallel_tasks = QSpinBox()
        self.max_parallel_tasks.setRange(1, 16)
        self.max_parallel_tasks.setValue(1)
        self.max_parallel_tasks.setToolTip("最多同时运行的音频转码任务；默认 1 个")
        self.max_parallel_tasks.setAccessibleName("音频任务最大并发数")

        concurrency_box = QWidget()
        concurrency_layout = QHBoxLayout(concurrency_box)
        concurrency_layout.setContentsMargins(0, 0, 0, 0)
        concurrency_layout.setSpacing(6)
        concurrency_lbl = QLabel("并发数")
        concurrency_lbl.setToolTip("最多同时运行的音频转码任务；默认 1 个")
        concurrency_layout.addWidget(concurrency_lbl)
        concurrency_layout.addWidget(parallelism_controls(self.max_parallel_tasks))

        for widget in (
            self.add_files,
            self.add_folder,
            self.recursive,
            self.skip_matching,
            self.auto_archive,
            concurrency_box,
        ):
            source_row.addWidget(widget)
        layout.addLayout(source_row)

        self.add_files.clicked.connect(self._choose_files)
        self.add_folder.clicked.connect(self._choose_folder)
        self.auto_archive.toggled.connect(lambda _checked: self.settings_changed.emit())
        self.skip_matching.toggled.connect(self._set_skip_matching_format)
        self.max_parallel_tasks.valueChanged.connect(self._parallelism_changed)

        settings_card = SurfaceCard(
            "音频输出参数 · 待启动任务采用当前设置",
            margins=(12, 5, 12, 5),
            spacing=4,
        )
        settings_layout = settings_card.body_layout

        format_row = FlowLayout(h_spacing=8, v_spacing=4)
        format_label = QLabel("格式")
        format_row.addWidget(format_label)
        format_options = [(key, spec.label, "") for key, spec in AUDIO_FORMATS.items()]
        self.format_segment = SegmentedControl(format_options, wrap=True)
        self.format_group = self.format_segment.group
        self.format_buttons: dict[str, QPushButton] = self.format_segment.buttons
        for key, btn in self.format_buttons.items():
            btn.setProperty("format_key", key)
        self.format_buttons["mp3"].setChecked(True)
        format_row.addWidget(self.format_segment)
        settings_layout.addLayout(format_row)

        sample_row = FlowLayout(h_spacing=8, v_spacing=4)
        sample_label = QLabel("采样频率")
        sample_label.setToolTip("自动尽量保留源采样频率；编码器不支持时自动适配")
        sample_row.addWidget(sample_label)

        sample_options: list[tuple[object, str, str]] = [
            ("auto", "自动", "尽量保留源采样频率；编码器不支持时自动适配"),
            *[
                (rate, f"{rate / 1000:g}k", f"采样频率 {rate / 1000:g} kHz")
                for rate in SAMPLE_RATES
            ],
            ("custom", "自定义", "输入自定义采样频率 (8–96 kHz)"),
        ]
        self.sample_segment = SegmentedControl(sample_options, wrap=True)
        self.sample_group = self.sample_segment.group
        self.sample_auto = self.sample_segment.buttons["auto"]
        self.sample_buttons: dict[int, QPushButton] = {
            rate: self.sample_segment.buttons[rate] for rate in SAMPLE_RATES
        }
        self.sample_custom_button = self.sample_segment.buttons["custom"]
        sample_row.addWidget(self.sample_segment)

        self.sample_custom = QDoubleSpinBox()
        self.sample_custom.setRange(8, 96)
        self.sample_custom.setDecimals(3)
        self.sample_custom.setSingleStep(0.1)
        self.sample_custom.setValue(44.1)
        self.sample_custom.setSuffix(" kHz")
        self.sample_custom.setKeyboardTracking(False)
        self.sample_custom.setMinimumWidth(112)
        self.sample_custom.setAccessibleName("自定义采样频率")
        self.sample_custom.setToolTip("自定义采样频率 8–96 kHz；仍需符合所选编码器的支持范围")
        sample_row.addWidget(self.sample_custom)

        self.sample_error = text_label("", "fieldError")
        self.sample_error.hide()
        sample_row.addWidget(self.sample_error)
        settings_layout.addLayout(sample_row)

        bitrate_row = FlowLayout(h_spacing=8, v_spacing=4)
        bitrate_label = QLabel("目标码率")
        bitrate_label.setToolTip("有损格式的目标码率 (kbps)；较高码率通常产生较大文件")
        bitrate_row.addWidget(bitrate_label)

        bitrate_options: list[tuple[object, str, str]] = [
            *[(rate, str(rate), f"目标码率 {rate} kbps") for rate in LOSSY_BITRATES_KBPS],
            ("custom", "自定义", "输入自定义目标码率 (kbps)"),
        ]
        self.bitrate_segment = SegmentedControl(bitrate_options, wrap=True)
        self.bitrate_group = self.bitrate_segment.group
        self.bitrate_buttons: dict[int, QPushButton] = {
            rate: self.bitrate_segment.buttons[rate] for rate in LOSSY_BITRATES_KBPS
        }
        self.bitrate_custom_button = self.bitrate_segment.buttons["custom"]
        self.bitrate_buttons[192].setChecked(True)
        bitrate_row.addWidget(self.bitrate_segment)

        self.bitrate_custom = QSpinBox()
        self.bitrate_custom.setRange(16, 512)
        self.bitrate_custom.setValue(192)
        self.bitrate_custom.setSuffix(" kbps")
        self.bitrate_custom.setKeyboardTracking(False)
        self.bitrate_custom.setMinimumWidth(104)
        self.bitrate_custom.setAccessibleName("自定义目标码率")
        self.bitrate_custom.setToolTip("自定义目标码率；有效范围依输出格式与采样频率而变")
        bitrate_row.addWidget(self.bitrate_custom)

        self.bitrate_error = text_label("", "fieldError")
        self.bitrate_error.hide()
        bitrate_row.addWidget(self.bitrate_error)
        settings_layout.addLayout(bitrate_row)

        form_label_width = max(
            lbl.sizeHint().width() for lbl in (format_label, sample_label, bitrate_label)
        )
        for lbl in (format_label, sample_label, bitrate_label):
            lbl.setMinimumWidth(form_label_width)

        self.format_group.buttonClicked.connect(self._format_changed)
        self.format_group.buttonClicked.connect(lambda _button: self.settings_changed.emit())
        self.sample_group.buttonClicked.connect(self._format_changed)
        self.sample_group.buttonClicked.connect(lambda _button: self.settings_changed.emit())
        self.bitrate_group.buttonClicked.connect(self._format_changed)
        self.bitrate_group.buttonClicked.connect(lambda _button: self.settings_changed.emit())
        self.sample_custom.valueChanged.connect(self._custom_sample_changed)
        self.bitrate_custom.valueChanged.connect(self._custom_bitrate_changed)
        layout.addWidget(settings_card)

        self.table = QTableWidget(0, 5)
        self.table.setHorizontalHeaderLabels(["序号", "音频 · 源信息", "状态", "进度 / 结果位置", "操作"])
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.verticalHeader().setVisible(False)
        setup_interactive_table(
            self.table,
            column_widths={0: 52, 1: 280, 2: 94, 3: 280, 4: 54},
            stretch_columns=(1, 3),
        )
        self.table.setItemDelegateForColumn(1, VideoCellDelegate(self.table))
        self.table.itemSelectionChanged.connect(self._refresh_actions)
        self.table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self._show_context_menu)

        empty_add = text_button("添加音频", "primaryButton", "add")
        empty_add.clicked.connect(self._choose_files)
        empty_folder = text_button("添加目录", icon_name="folder")
        empty_folder.clicked.connect(self._choose_folder)
        empty_state = EmptyState(
            "audio",
            "音频队列为空",
            "点击添加音频或目录，也可以直接将音频文件拖放到此处。",
            [empty_add, empty_folder],
        )
        attach_table_empty_state(self.table, empty_state)
        self.table.setMinimumHeight(max(180, empty_state.minimumSizeHint().height() + 42))
        layout.addWidget(self.table, 1)

        actions = FlowLayout(h_spacing=8, v_spacing=4)
        self.start_one = text_button("开始", "primaryButton", "play")
        self.pause_one = text_button("暂停", icon_name="pause")
        self.stop_one = text_button("停止", icon_name="stop")
        self.start_all = text_button("全部开始", icon_name="play")
        self.pause_all = text_button("全部暂停", icon_name="pause")
        self.remove_all = text_button("移除全部")
        for button in (
            self.start_one,
            self.pause_one,
            self.stop_one,
            self.start_all,
            self.pause_all,
            self.remove_all,
        ):
            actions.addWidget(button)
        layout.addLayout(actions)

        self.start_one.clicked.connect(lambda: self._start(self._selected()))
        self.start_all.clicked.connect(lambda: self._start(self.tasks))
        self.pause_one.clicked.connect(lambda: self._pause(self._selected()))
        self.pause_all.clicked.connect(lambda: self._pause(self.tasks))
        self.stop_one.clicked.connect(lambda: self._stop(self._selected()))
        self.remove_all.clicked.connect(self._remove_all)

        enable_file_drop(
            self,
            self._import,
            accept_files=True,
            accept_dirs=True,
            extensions=AUDIO_EXTENSIONS,
            extra_targets=[self.table.viewport()],
        )

        self._format_changed()
        self._refresh_actions()

    def restore_settings(self, values: dict[str, object]) -> None:
        """Restore optional audio preferences without altering old video settings."""
        key = values.get("audio_format")
        self.auto_archive.setChecked(
            values.get("audio_archive_behavior") == "replace_smaller"
            and values.get("audio_auto_archive") is True
        )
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
        return next(
            (rate for rate, choice in self.sample_buttons.items() if choice is button),
            None,
        )

    def _selected_bitrate(self) -> int | None:
        if not AUDIO_FORMATS[self._format_key()].lossy:
            return None
        button = self.bitrate_group.checkedButton()
        if button is self.bitrate_custom_button:
            return self.bitrate_custom.value()
        return next(
            (rate for rate, choice in self.bitrate_buttons.items() if choice is button),
            192,
        )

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
        custom_sample_active = self.sample_custom_button.isChecked() and self.sample_custom_button.isEnabled()
        self.sample_custom.setVisible(custom_sample_active)
        self.sample_custom.setEnabled(custom_sample_active)

        sample_rate = self._selected_sample_rate()
        sample_invalid = (
            custom_sample_active
            and sample_rate is not None
            and (
                not 8000 <= sample_rate <= 96000
                or (allowed_samples is not None and sample_rate not in allowed_samples)
            )
        )
        self.sample_custom.setProperty("invalid", sample_invalid)
        repolish(self.sample_custom)
        if sample_invalid and sample_rate is not None:
            msg = f"{AUDIO_FORMATS[key].label} 不支持 {sample_rate / 1000:g} kHz"
            self.sample_error.setText(msg)
            self.sample_error.show()
            self.sample_custom.setToolTip(f"{msg}；请选择有效采样频率")
        else:
            self.sample_error.hide()
            self.sample_custom.setToolTip("自定义采样频率 8–96 kHz；仍需符合所选编码器的支持范围")

        self.bitrate_custom_button.setEnabled(lossy)
        if lossy:
            lower, upper = audio_bitrate_bounds(key)
            self.bitrate_custom.blockSignals(True)
            try:
                self.bitrate_custom.setRange(lower, upper)
            finally:
                self.bitrate_custom.blockSignals(False)
        for rate, button in self.bitrate_buttons.items():
            button.setEnabled(
                lossy
                and rate in allowed_bitrates
                and audio_rate_error(
                    key, sample_rate if not sample_invalid else None, rate
                )
                is None
            )
        if lossy:
            selected_bitrate = self.bitrate_group.checkedButton()
            if selected_bitrate in self.bitrate_buttons.values() and not selected_bitrate.isEnabled():
                valid = [
                    rate for rate, button in self.bitrate_buttons.items() if button.isEnabled()
                ]
                fallback = max(
                    (rate for rate in valid if rate <= (self._selected_bitrate() or 192)),
                    default=valid[0],
                )
                self.bitrate_buttons[fallback].setChecked(True)

        custom_bitrate_active = lossy and self.bitrate_custom_button.isChecked()
        self.bitrate_custom.setVisible(custom_bitrate_active)
        self.bitrate_custom.setEnabled(custom_bitrate_active)
        bitrate_err = (
            audio_rate_error(
                key,
                sample_rate if not sample_invalid else None,
                self.bitrate_custom.value(),
            )
            if custom_bitrate_active
            else None
        )
        self.bitrate_custom.setProperty("invalid", bool(bitrate_err))
        repolish(self.bitrate_custom)
        if bitrate_err:
            self.bitrate_error.setText(bitrate_err)
            self.bitrate_error.show()
        else:
            self.bitrate_error.hide()
        self.bitrate_custom.setToolTip(
            "无损格式不使用目标码率"
            if not lossy
            else f"可用范围 {audio_bitrate_bounds(key)[0]}–{audio_bitrate_bounds(key)[1]} kbps"
        )

    def _options(self) -> AudioOptions:
        key = self._format_key()
        options = AudioOptions(
            key,
            self._selected_sample_rate(),
            self._selected_bitrate(),
            self.output_directory(),
        )
        options.validate()
        return options

    def _choose_files(self) -> None:
        filters = (
            "音频文件 ("
            + " ".join(f"*{extension}" for extension in sorted(AUDIO_EXTENSIONS))
            + ");;所有文件 (*)"
        )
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

    def _add_task(
        self,
        path: Path,
        info: AudioInfo,
        options: AudioOptions,
        auto_archive: bool,
    ) -> None:
        if path in self.task_ids:
            return
        task = AudioTask(uuid4().hex, path, options, info, auto_archive)
        self._insert_task(task)

    def _insert_task(self, task: AudioTask) -> None:
        """Paint an imported or restored task without changing its saved settings."""
        path, info = task.source, task.media
        self.task_ids.add(path)
        self.tasks.append(task)
        self.sources_changed.emit()
        row = self.table.rowCount()
        self.table.insertRow(row)
        self.table.setRowHeight(row, row_height_for_font(self.table.fontMetrics()))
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
        self.table.setCellWidget(
            row,
            4,
            remove_row_button(
                f"从音频队列移除 {path.name}",
                "从队列移除，不删除源文件或输出文件",
                lambda item=task: self._remove_task(item),
            ),
        )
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
                if not isinstance(options_data, dict) or not isinstance(
                    options_data.get("output_dir"), str
                ):
                    raise ValueError("音频参数无效")
                options = AudioOptions(
                    options_data["format_key"],
                    options_data.get("sample_rate"),
                    options_data.get("bitrate_kbps"),
                    Path(options_data["output_dir"]),
                )
                options.validate()
                if source in self.task_ids:
                    continue
                status = record.get("status")
                if status in {"已归档", "已跳过"}:
                    continue
                if status not in {
                    "待开始",
                    "已暂停",
                    "失败",
                    "已停止",
                    "已完成",
                    "已归档",
                    "已跳过",
                    "输出已删除",
                }:
                    status = "已暂停"
                saved_progress = checkpoint_progress("audio", identifier)
                if status in {"失败", "已停止"} and saved_progress:
                    status = "已暂停"
                output = record.get("output")
                task = AudioTask(
                    identifier,
                    source,
                    options,
                    AudioInfo(**media_fields(record.get("media"), AudioInfo)),
                    auto_archive=record.get("auto_archive") is True,
                    status=status,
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

    def _show_context_menu(self, pos: QPoint) -> None:
        item = self.table.itemAt(pos)
        if item is not None and not item.isSelected():
            self.table.selectRow(item.row())
        selected = self._selected()
        if not selected:
            return
        task = selected[0]
        menu = QMenu(self)
        open_act = menu.addAction("打开所在目录")
        open_act.triggered.connect(
            lambda: QDesktopServices.openUrl(QUrl.fromLocalFile(str(task.source.parent)))
        )
        resumable = {"待开始", "已暂停", "暂停中", "失败", "已停止", "输出已删除"}
        if any(t.status in resumable for t in selected):
            start_act = menu.addAction("开始所选")
            start_act.triggered.connect(lambda: self._start(selected))
        if any(t.identifier in self.active or t.status in {"待开始", "正在排队"} for t in selected):
            stop_act = menu.addAction("停止所选")
            stop_act.triggered.connect(lambda: self._stop(selected))
        remove_act = menu.addAction("移除所选")
        remove_act.setEnabled(all(t.identifier not in self.active for t in selected))
        remove_act.triggered.connect(
            lambda: [self._remove_task(t) for t in reversed(selected)]
        )
        menu.exec(self.table.viewport().mapToGlobal(pos))

    def _update_row(self, task: AudioTask) -> None:
        row = self.tasks.index(task)
        item = self.table.item(row, 2)
        item.setText(task.status)
        item.setToolTip(task.message or task.status)
        outcome = self.table.cellWidget(row, 3)
        assert isinstance(outcome, QueueOutcomeWidget)
        if task.status in {"已完成", "已归档", "已跳过", "失败", "已停止", "输出已删除"}:
            outcome.show_result(task.output, task.message, error=(task.status == "失败"))
        else:
            fmt = AUDIO_FORMATS[task.options.format_key]
            if fmt.lossy:
                rate = effective_audio_bitrate_bps(task.options, task.media)
                note = "根据实际采用的目标码率估算；封装和可变码率会使最终大小不同"
            elif task.options.format_key == "wav":
                sample_rate = task.options.sample_rate or task.media.sample_rate
                rate = (
                    sample_rate * task.media.channels * 16
                    if sample_rate and task.media.channels
                    else None
                )
                note = (
                    "按 16 位 PCM 数据估算，另有少量文件头开销"
                    if rate
                    else "源采样频率或声道数未知，暂无法估算输出大小"
                )
            else:
                rate = None
                note = "FLAC 大小取决于音频内容，编码完成前无法可靠估算"
            outcome.show_progress(task, audio_projection_bps=rate, audio_estimate_note=note)
        remove_cell = self.table.cellWidget(row, 4)
        remove_btn = remove_cell.findChild(QPushButton) if remove_cell is not None else None
        if isinstance(remove_btn, QPushButton):
            remove_btn.setEnabled(task.identifier not in self.active)
        self._refresh_actions()
        self.queue_changed.emit()

    def _refresh_actions(self) -> None:
        selected = self._selected()
        resumable = {"待开始", "已暂停", "暂停中", "失败", "已停止", "输出已删除"}
        pauseable = {"待开始", "正在排队", "运行中"}
        self.start_one.setEnabled(any(task.status in resumable for task in selected))
        self.pause_one.setEnabled(any(task.status in pauseable for task in selected))
        self.stop_one.setEnabled(
            any(
                task.status
                not in {"已完成", "已归档", "已跳过", "失败", "已停止", "输出已删除", "归档中"}
                for task in selected
            )
        )
        self.start_all.setEnabled(any(task.status in resumable for task in self.tasks))
        self.pause_all.setEnabled(any(task.status in pauseable for task in self.tasks))
        self.remove_all.setEnabled(any(task.identifier not in self.active for task in self.tasks))

    def _is_same_format(self, task: AudioTask) -> bool:
        target_codecs = {
            "mp3": {"mp3"},
            "opus": {"opus"},
            "ogg": {"vorbis"},
            "aac": {"aac"},
            "flac": {"flac"},
            "wav": {"pcm_s16le"},
        }
        source_codec = (task.media.codec or "").strip().lower()
        return source_codec in target_codecs.get(task.options.format_key, set())

    def _can_skip_format(self, task: AudioTask) -> bool:
        return (
            task.status in {"待开始", "正在排队", "已暂停"}
            and task.identifier not in self.active
            and self._is_same_format(task)
        )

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
        removable = [task for task in self.tasks if task.identifier not in self.active]
        if len(removable) >= 2 and not confirm_destructive(
            self,
            "清空音频队列",
            f"将从音频队列移除 {len(removable)} 个未运行的条目。\n磁盘上的源文件与输出文件不会被删除。",
            "全部移除",
        ):
            return
        removed = sum(self._remove_task(task) for task in reversed(removable))
        self.status_message.emit(f"已从音频队列移除 {removed} 个条目")

    def _start(self, tasks: list[AudioTask]) -> None:
        for task in list(tasks):
            if task.status not in {"待开始", "已暂停", "暂停中", "失败", "已停止", "输出已删除"}:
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
            task = next(
                (item for item in self.tasks if item.ready and item.status == "正在排队"),
                None,
            )
            if not task:
                break
            try:
                options = self._options()
            except (ValueError, OSError) as error:
                for pending in self.tasks:
                    if pending.ready and pending.status == "正在排队":
                        pending.ready, pending.status, pending.message = False, "待开始", str(error)
                        self._update_row(pending)
                self.status_message.emit(f"音频参数无效：{error}")
                break
            if self.skip_matching_format_enabled:
                task.options = options
                if self._can_skip_format(task):
                    self._skip_matching_tasks([task])
                    continue
            old_encoding = (
                task.options.format_key,
                task.options.sample_rate,
                task.options.bitrate_kbps,
            )
            new_encoding = (options.format_key, options.sample_rate, options.bitrate_kbps)
            if old_encoding != new_encoding:
                try:
                    had_progress = checkpoint_media_seconds("audio", task.identifier) > 0
                    discard_checkpoint("audio", task.identifier)
                except (OSError, ValueError) as error:
                    task.ready, task.status, task.message = (
                        False,
                        "失败",
                        f"无法重置旧参数检查点：{error}",
                    )
                    self._update_row(task)
                    continue
                task.progress = 0
                if had_progress:
                    self.status_message.emit(f"{task.source.name}：参数已变更，将从头重新转换")
            task.options = options
            task.auto_archive = self.auto_archive.isChecked()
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

    def _progress(
        self,
        identifier: str,
        percent: int,
        elapsed: float,
        speed: float,
        remaining: float,
        bitrate: float,
    ) -> None:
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
            task.status = {
                "paused": "已暂停",
                "running": "运行中",
                "archiving": "归档中",
            }.get(state, task.status)
            self._update_row(task)

    def _result(
        self, identifier: str, status: str, output: Path | None, message: str
    ) -> None:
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
