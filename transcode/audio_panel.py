"""Audio task page with asynchronous import, serial encoding and queue controls."""

import logging
import math
from dataclasses import dataclass
from pathlib import Path
from collections.abc import Callable
from uuid import uuid4

from PySide6.QtCore import QThread, Signal, Qt
from PySide6.QtWidgets import (
    QAbstractItemView, QButtonGroup, QCheckBox, QComboBox, QFileDialog, QGroupBox,
    QHBoxLayout, QHeaderView, QLabel, QPushButton, QTableWidget,
    QTableWidgetItem, QVBoxLayout, QWidget,
)

from .audio_core import (
    AUDIO_EXTENSIONS, AUDIO_FORMATS, FORMAT_BITRATES_KBPS, FORMAT_SAMPLE_RATES,
    LOSSY_BITRATES_KBPS, SAMPLE_RATES,
    AudioInfo, AudioOptions, collect_audio, probe_audio, transcode_audio,
)
from .core import TranscodeStuck, UserCancelled
from .media_info import format_media_size
from .process import ProcessControl
from .queue_outcome import QueueOutcomeWidget
from .video_cell import VideoCellDelegate


LOG = logging.getLogger(__name__)


@dataclass
class AudioTask:
    """A source file and its immutable encoding settings plus mutable queue state."""

    identifier: str
    source: Path
    options: AudioOptions
    media: AudioInfo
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

        def progress(value: float | None, media_seconds: float, elapsed: float,
                     output_bitrate: float) -> None:
            speed = max(0.0, media_seconds / elapsed) if elapsed > 0 else 0.0
            duration = task.media.duration_seconds
            remaining = ((duration - media_seconds) / speed
                         if duration and duration > media_seconds and speed > 0 else -1.0)
            self.progress_changed.emit(
                task.identifier, -1 if value is None else int(value), elapsed,
                speed, remaining, output_bitrate,
            )

        try:
            output = transcode_audio(task.source, task.options, task.media, progress, self.control)
            self.result_ready.emit(task.identifier, "已完成", output, "音频转码完成")
            LOG.info("Audio converted %s -> %s", task.source, output)
        except UserCancelled:
            self.result_ready.emit(task.identifier, "已停止", None, "任务已停止，临时输出已清理")
        except (OSError, ValueError, RuntimeError, TranscodeStuck) as error:
            LOG.exception("Audio conversion failed: %s", task.source)
            self.result_ready.emit(task.identifier, "失败", None, str(error))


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
    """Provide an audio queue that snapshots the shared output directory on import."""

    status_message = Signal(str)
    settings_changed = Signal()
    sources_changed = Signal()
    activity_changed = Signal()
    output_changed = Signal()

    def __init__(self, output_directory: Callable[[], Path]) -> None:
        super().__init__()
        self.output_directory = output_directory
        self.tasks: list[AudioTask] = []
        self.task_ids: set[Path] = set()
        self.importer: AudioImportThread | None = None
        self.import_error = ""
        self.active: AudioWorker | None = None
        self._closing = False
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
        source_row.addWidget(self.add_files)
        source_row.addWidget(self.add_folder)
        source_row.addWidget(self.recursive)
        source_row.addStretch()
        layout.addLayout(source_row)
        self.add_files.clicked.connect(self._choose_files)
        self.add_folder.clicked.connect(self._choose_folder)

        settings = QGroupBox("音频输出参数 · 加入队列时生效")
        settings_layout = QVBoxLayout(settings)
        settings_layout.setSpacing(6)
        options_row = QHBoxLayout()
        options_row.setSpacing(8)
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
        options_row.addWidget(QLabel("采样频率"))
        self.sample_rate = QComboBox()
        self.sample_rate.addItem("自动 · 优先原采样", None)
        for rate in SAMPLE_RATES:
            self.sample_rate.addItem(f"{rate / 1000:g} kHz", rate)
        self.sample_rate.setFixedWidth(150)
        options_row.addWidget(self.sample_rate)
        options_row.addWidget(QLabel("码率"))
        self.bitrate = QComboBox()
        for rate in LOSSY_BITRATES_KBPS:
            self.bitrate.addItem(f"{rate} kbps", rate)
        self.bitrate.setCurrentIndex(self.bitrate.findData(192))
        self.bitrate.setFixedWidth(115)
        options_row.addWidget(self.bitrate)
        options_row.addStretch()
        settings_layout.addLayout(options_row)
        directory_hint = QLabel("音频和视频共用“输出”页的目录；加入队列时保存当时的路径。")
        directory_hint.setWordWrap(True)
        settings_layout.addWidget(directory_hint)
        self.format_group.buttonClicked.connect(self._format_changed)
        self.format_group.buttonClicked.connect(lambda _button: self.settings_changed.emit())
        self.sample_rate.currentIndexChanged.connect(lambda _index: self.settings_changed.emit())
        self.bitrate.currentIndexChanged.connect(lambda _index: self.settings_changed.emit())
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
        if isinstance(key, str) and key in self.format_buttons:
            self.format_buttons[key].setChecked(True)
        index = self.sample_rate.findData(values.get("audio_sample_rate"))
        if index >= 0:
            self.sample_rate.setCurrentIndex(index)
        index = self.bitrate.findData(values.get("audio_bitrate_kbps"))
        if index >= 0:
            self.bitrate.setCurrentIndex(index)
        self._format_changed()

    def settings(self) -> dict[str, object]:
        """Return only preferences; queue entries already own their snapshots."""
        return {
            "audio_format": self._format_key(),
            "audio_sample_rate": self.sample_rate.currentData(),
            "audio_bitrate_kbps": self.bitrate.currentData(),
        }

    def _format_key(self) -> str:
        """Return the selected format key shared by UI settings and encoding."""
        button = self.format_group.checkedButton()
        return str(button.property("format_key")) if button else "mp3"

    def _format_changed(self, *_args: object) -> None:
        key = self._format_key()
        lossy = AUDIO_FORMATS[key].lossy
        self.bitrate.setEnabled(lossy)
        self.bitrate.setToolTip("无损格式不使用目标码率" if not lossy else "有损编码的目标平均码率")
        allowed_samples = FORMAT_SAMPLE_RATES.get(key, SAMPLE_RATES)
        allowed_bitrates = FORMAT_BITRATES_KBPS.get(key, LOSSY_BITRATES_KBPS)
        for index in range(self.sample_rate.count()):
            rate = self.sample_rate.itemData(index)
            self.sample_rate.model().item(index).setEnabled(rate is None or rate in allowed_samples)
        for index in range(self.bitrate.count()):
            rate = self.bitrate.itemData(index)
            self.bitrate.model().item(index).setEnabled(not lossy or rate in allowed_bitrates)
        if self.sample_rate.currentData() not in (None, *allowed_samples):
            self.sample_rate.setCurrentIndex(0)
        if lossy and self.bitrate.currentData() not in allowed_bitrates:
            self.bitrate.setCurrentIndex(self.bitrate.findData(192))

    def _options(self) -> AudioOptions:
        key = self._format_key()
        options = AudioOptions(
            key, self.sample_rate.currentData(),
            self.bitrate.currentData() if AUDIO_FORMATS[key].lossy else None,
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
        worker.item_found.connect(lambda path, info: self._add_task(path, info, options))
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

    def _add_task(self, path: Path, info: AudioInfo, options: AudioOptions) -> None:
        if path in self.task_ids:
            return
        task = AudioTask(uuid4().hex, path, options, info)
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

    def _selected(self) -> list[AudioTask]:
        return [self.tasks[index.row()] for index in self.table.selectionModel().selectedRows()]

    def _update_row(self, task: AudioTask) -> None:
        row = self.tasks.index(task)
        item = self.table.item(row, 2)
        item.setText(task.status)
        item.setToolTip(task.message or task.status)
        outcome = self.table.cellWidget(row, 3)
        assert isinstance(outcome, QueueOutcomeWidget)
        if task.status in {"已完成", "失败", "已停止", "输出已删除"}:
            outcome.show_result(task.output, task.message)
        else:
            outcome.show_progress(task)
        remove = self.table.cellWidget(row, 4)
        if isinstance(remove, QPushButton):
            remove.setEnabled(not (self.active and self.active.task is task))
        self._refresh_actions()

    def _refresh_actions(self) -> None:
        selected = self._selected()
        resumable = {"待开始", "已暂停", "暂停中", "失败", "已停止", "输出已删除"}
        pauseable = {"待开始", "正在排队", "运行中"}
        self.start_one.setEnabled(any(task.status in resumable for task in selected))
        self.pause_one.setEnabled(any(task.status in pauseable for task in selected))
        self.stop_one.setEnabled(any(task.status not in {"已完成", "失败", "已停止", "输出已删除"} for task in selected))
        self.start_all.setEnabled(any(task.status in resumable for task in self.tasks))
        self.pause_all.setEnabled(any(task.status in pauseable for task in self.tasks))
        self.remove_all.setEnabled(any(not (self.active and self.active.task is task)
                                       for task in self.tasks))

    def _remove_task(self, task: AudioTask) -> bool:
        """Drop a non-running row only; files on disk remain untouched."""
        if self.active and self.active.task is task:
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
        return True

    def _remove_all(self) -> None:
        removed = sum(self._remove_task(task) for task in reversed(self.tasks[:]))
        self.status_message.emit(f"已从音频队列移除 {removed} 个条目")

    def _start(self, tasks: list[AudioTask]) -> None:
        for task in list(tasks):
            if task.status not in {"待开始", "已暂停", "暂停中", "失败", "已停止", "输出已删除"}:
                continue
            if self.active and self.active.task is task:
                self.active.control.resume()
                task.status = "运行中"
            else:
                task.ready = True
                task.status = "正在排队"
                task.progress = 0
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
            if self.active and self.active.task is task and task.status == "运行中":
                self.active.control.pause()
                task.status = "暂停中"
            elif task.status in {"待开始", "正在排队"}:
                task.ready = False
                task.status = "已暂停"
            self._update_row(task)

    def _stop(self, tasks: list[AudioTask]) -> None:
        for task in list(tasks):
            if self.active and self.active.task is task:
                self.active.control.cancel()
                task.status = "正在停止"
            elif task.status not in {"已完成", "失败", "已停止", "输出已删除"}:
                task.ready = False
                task.status = "已停止"
                task.message = "任务已停止"
            self._update_row(task)

    def _schedule(self) -> None:
        if self.active or self._closing:
            return
        task = next((item for item in self.tasks if item.ready and item.status == "正在排队"), None)
        if not task:
            self._refresh_actions()
            return
        task.ready = False
        task.status = "运行中"
        self._update_row(task)
        worker = AudioWorker(task)
        self.active = worker
        self.activity_changed.emit()
        worker.progress_changed.connect(self._progress)
        worker.state_changed.connect(self._state)
        worker.result_ready.connect(self._result)
        worker.finished.connect(self._worker_finished)
        worker.start()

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
            task.status = {"paused": "已暂停", "running": "运行中"}.get(state, task.status)
            self._update_row(task)

    def _result(self, identifier: str, status: str, output: Path | None, message: str) -> None:
        task = next((item for item in self.tasks if item.identifier == identifier), None)
        if not task:
            return
        task.status = status
        task.output = output
        task.message = message
        if status == "已完成":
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
        if self.active:
            self.active.deleteLater()
            self.active = None
            self.activity_changed.emit()
        self._schedule()

    def shutdown(self) -> bool:
        """Stop owned workers before their widgets can be destroyed."""
        self._closing = True
        if self.active:
            self.active.control.cancel()
            if not self.active.wait(15000):
                self._closing = False
                return False
        if self.importer:
            self.importer.requestInterruption()
            if not self.importer.wait(12000):
                self._closing = False
                return False
        return True
