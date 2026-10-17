"""PySide6 desktop queue for the existing FFmpeg transcoder."""
from __future__ import annotations

import logging
import math
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from PySide6.QtCore import QThread, Qt, QTimer, Signal, QUrl, QSize
from PySide6.QtGui import QCloseEvent, QDesktopServices, QIcon, QPixmap
from PySide6.QtWidgets import (
    QApplication, QCheckBox, QComboBox, QDoubleSpinBox, QFileDialog, QFormLayout, QGridLayout, QHBoxLayout,
    QLabel, QLineEdit, QMainWindow, QMessageBox, QProgressBar, QPushButton,
    QSpinBox, QStackedWidget, QTableWidget, QTableWidgetItem, QVBoxLayout,
    QWidget, QHeaderView, QAbstractItemView,
)

from .archive import archive_transcoded_videos
from .core import (
    DEFAULT_CRF, DEFAULT_PRESET, VIDEO_PROFILES, collect_videos, ensure_tools,
    parse_bitrate, resolve_encoder_preset,
)
from .process import ProcessControl, transcode_video
from .settings import data_directory, export_log, load_settings, save_settings, setup_logging

LOG = logging.getLogger(__name__)
FINISHED = {"已完成", "已归档", "已跳过", "未归档", "失败", "已停止"}


@dataclass
class Task:
    """A queue item owns a snapshot of settings taken when it was added."""

    identifier: str
    source: Path
    codec: str
    crf: int
    preset: str
    fps: float | None
    max_bitrate: str | None
    output_dir: Path
    auto_archive: bool
    preserve_source: bool
    ready: bool = False
    status: str = "待开始"
    progress: int = 0
    result: dict | None = None


@dataclass(frozen=True)
class ConversionSettings:
    """Validated options captured before an asynchronous import begins."""

    codec: str
    crf: int
    preset: str
    fps: float | None
    max_bitrate: str | None
    output_dir: Path
    auto_archive: bool
    preserve_source: bool


class ImportThread(QThread):
    """Discover videos and decode preview frames without blocking Qt's event loop."""

    item_found = Signal(str, bytes)
    error = Signal(str)
    count_found = Signal(int)

    def __init__(self, path: Path, recursive: bool, output_dir: Path,
                 files: list[Path] | None = None) -> None:
        super().__init__()
        self.path, self.recursive, self.output_dir = path, recursive, output_dir
        self.files = files

    def run(self) -> None:
        try:
            videos = (self.files if self.files is not None else
                      collect_videos(self.path, self.recursive, self.output_dir))
            self.count_found.emit(len(videos))
            for video in videos:
                if self.isInterruptionRequested():
                    break
                image = b""
                try:
                    result = subprocess.run([
                        "ffmpeg", "-hide_banner", "-loglevel", "error", "-ss", "1",
                        "-i", str(video), "-frames:v", "1", "-vf", "scale=96:-2",
                        "-f", "image2pipe", "-vcodec", "mjpeg", "pipe:1",
                    ], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=8, check=False)
                    if result.returncode == 0:
                        image = result.stdout
                except (OSError, subprocess.TimeoutExpired):
                    pass  # The item remains usable without a preview.
                self.item_found.emit(str(video), image)
        except (OSError, ValueError) as error:
            self.error.emit(f"扫描失败：{error}")
            LOG.exception("Import failed: %s", self.path)


class TaskThread(QThread):
    """Run one transcoding or archiving operation and emit only Qt signals."""

    progress_changed = Signal(str, int)
    state_changed = Signal(str, str)
    result_ready = Signal(str, object)

    def __init__(self, task: Task, archive_only: bool = False) -> None:
        super().__init__()
        self.task = task
        self.archive_only = archive_only
        self.control = ProcessControl(
            state_callback=lambda state: self.state_changed.emit(task.identifier, state)
        )

    def run(self) -> None:
        task = self.task
        try:
            if self.archive_only:
                assert task.result is not None
                result = archive_transcoded_videos([dict(task.result)], task.preserve_source)[0]
            else:
                ensure_tools(task.codec)
                task.output_dir.mkdir(parents=True, exist_ok=True)
                result = transcode_video(
                    task.source, task.codec, task.crf, task.preset, task.fps,
                    task.max_bitrate, task.output_dir, "force", False, 0.03,
                    progress_callback=lambda value: self.progress_changed.emit(
                        task.identifier, -1 if value is None else int(value)
                    ), control=self.control,
                )
                if (task.auto_archive and result["status"] in {"success", "low_saving"}
                        and not self.control.cancel_requested.is_set()):
                    self.state_changed.emit(task.identifier, "archiving")
                    result = archive_transcoded_videos([result], task.preserve_source)[0]
            self.result_ready.emit(task.identifier, result)
            LOG.info("Task %s %s: %s", task.identifier, result["status"], task.source)
        except Exception as error:
            # This is the worker boundary: always signal failure to the UI.
            LOG.exception("Task failed: %s", task.source)
            self.result_ready.emit(task.identifier, {
                "status": "error", "input": task.source, "output": None,
                "message": str(error), "archived_to": None,
            })


class MainWindow(QMainWindow):
    """Own the queue state, background worker lifetime, and visible task status."""

    def __init__(self, log_path: Path) -> None:
        super().__init__()
        self.log_path = log_path
        self.tasks: list[Task] = []
        self.task_ids: set[Path] = set()
        self.active: TaskThread | None = None
        self.importer: ImportThread | None = None
        self.import_settings: ConversionSettings | None = None
        self.setWindowTitle("视频转码")
        self.resize(1120, 690)
        self.setMinimumSize(780, 500)
        self._build_ui()
        try:
            settings = load_settings()
        except (OSError, ValueError) as error:
            settings = {}
            LOG.warning("Settings unavailable: %s", error)
            self.statusBar().showMessage(f"无法读取设置，使用默认值：{error}")
        self.output_path.setText(str(settings.get("output_dir") or data_directory() / "output"))
        self.codec.setCurrentIndex(1 if settings.get("codec") == "av1" else 0)
        profile_index = self.profile.findData(settings.get("profile"))
        self.profile.setCurrentIndex(max(profile_index, 0))
        try:
            self.crf.setValue(int(settings.get("crf", self.crf.value())))
        except (TypeError, ValueError, OverflowError):
            LOG.warning("Invalid stored CRF; using profile default")
        preset_index = self.speed_preset.findText(str(settings.get("preset", self.speed_preset.currentText())))
        self.speed_preset.setCurrentIndex(
            preset_index if preset_index >= 0 else self.speed_preset.findText(DEFAULT_PRESET)
        )
        try:
            saved_fps = float(settings.get("fps") or 0)
            if math.isfinite(saved_fps) and 0 <= saved_fps <= 240:
                self.fps.setValue(saved_fps)
        except (TypeError, ValueError, OverflowError):
            LOG.warning("Invalid stored FPS; using profile default")
        self.max_bitrate.setText(str(settings.get("max_bitrate") or ""))
        self.auto_archive.setChecked(bool(settings.get("auto_archive", False)))
        self.preserve_source.setChecked(bool(settings.get("preserve_source", True)))
        self._refresh_actions()

    def _build_ui(self) -> None:
        host = QWidget()
        outer = QHBoxLayout(host)
        outer.setContentsMargins(8, 8, 8, 8)
        outer.setSpacing(8)
        nav = QVBoxLayout()
        brand = QLabel("视频转码")
        brand.setStyleSheet("font-size: 17px; font-weight: 650; padding: 8px 4px;")
        nav.addWidget(brand)
        tasks_button = QPushButton("任务队列")
        settings_button = QPushButton("设置与日志")
        tasks_button.setCheckable(True)
        settings_button.setCheckable(True)
        tasks_button.setChecked(True)
        tasks_button.clicked.connect(lambda: self.pages.setCurrentIndex(0))
        settings_button.clicked.connect(lambda: self.pages.setCurrentIndex(1))
        nav.addWidget(tasks_button)
        nav.addStretch()
        nav.addWidget(settings_button)
        nav_host = QWidget()
        nav_host.setFixedWidth(128)
        nav_host.setLayout(nav)
        outer.addWidget(nav_host)
        self.pages = QStackedWidget()
        self.pages.addWidget(self._task_page())
        self.pages.addWidget(self._settings_page())
        self.pages.currentChanged.connect(lambda index: (
            tasks_button.setChecked(index == 0), settings_button.setChecked(index == 1)
        ))
        outer.addWidget(self.pages, 1)
        self.setCentralWidget(host)
        self.statusBar().showMessage("添加视频或目录，选择任务后开始")
        self.setStyleSheet("""
            QPushButton { min-height: 28px; padding: 2px 9px; }
            QPushButton:focus, QLineEdit:focus, QComboBox:focus, QTableWidget:focus {
                border: 2px solid #2257a5;
            }
            QTableWidget { gridline-color: #a8abb0; }
        """)

    def _task_page(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(6, 2, 6, 2)
        layout.setSpacing(8)
        heading = QLabel("任务队列")
        heading.setStyleSheet("font-size: 18px; font-weight: 650;")
        layout.addWidget(heading)
        source_row = QHBoxLayout()
        self.add_file = QPushButton("＋ 添加视频")
        self.add_folder = QPushButton("＋ 添加目录")
        self.recursive = QCheckBox("包括子目录")
        self.add_file.clicked.connect(self._choose_files)
        self.add_folder.clicked.connect(self._choose_folder)
        for widget in (self.add_file, self.add_folder, self.recursive):
            source_row.addWidget(widget)
        source_row.addStretch()
        layout.addLayout(source_row)
        options = QHBoxLayout()
        options.addWidget(QLabel("格式"))
        self.codec = QComboBox()
        self.codec.addItems(["H.265 (MP4)", "AV1 (MP4)"])
        options.addWidget(self.codec)
        options.addWidget(QLabel("场景"))
        self.profile = QComboBox()
        self.profile.addItem("默认（原帧率）", None)
        for key in sorted(VIDEO_PROFILES):
            self.profile.addItem(key, key)
        options.addWidget(self.profile)
        self.auto_archive = QCheckBox("自动归档")
        self.auto_archive.setToolTip("每个任务校验成功后归档；是否覆盖源文件由“保留原文件”决定")
        self.preserve_source = QCheckBox("保留原文件")
        self.preserve_source.setToolTip("默认开启；关闭后归档可能替换或删除源视频")
        options.addWidget(self.auto_archive)
        options.addWidget(self.preserve_source)
        options.addStretch()
        layout.addLayout(options)
        parameters = QGridLayout()
        parameters.addWidget(QLabel("质量 CRF"), 0, 0)
        self.crf = QSpinBox()
        self.crf.setRange(0, 63)
        self.crf.setValue(DEFAULT_CRF)
        self.crf.setToolTip("越低画质越高，文件通常越大；H.265 常用 24–30，AV1 常用 28–36")
        parameters.addWidget(self.crf, 0, 1)
        parameters.addWidget(QLabel("速度"), 0, 2)
        self.speed_preset = QComboBox()
        self.speed_preset.addItems([
            "ultrafast", "superfast", "veryfast", "faster", "fast",
            "medium", "slow", "slower", "veryslow",
        ])
        self.speed_preset.setCurrentText(DEFAULT_PRESET)
        self.speed_preset.setToolTip("AV1 会自动映射到 libsvtav1 的数值档位")
        parameters.addWidget(self.speed_preset, 0, 3)
        parameters.addWidget(QLabel("帧率上限"), 1, 0)
        self.fps = QDoubleSpinBox()
        self.fps.setRange(0, 240)
        self.fps.setDecimals(2)
        self.fps.setSpecialValueText("保持原帧率")
        self.fps.setToolTip("仅在源帧率更高时降帧；0 表示保持原帧率")
        parameters.addWidget(self.fps, 1, 1)
        parameters.addWidget(QLabel("峰值码率"), 1, 2)
        self.max_bitrate = QLineEdit()
        self.max_bitrate.setMaximumWidth(130)
        self.max_bitrate.setPlaceholderText("不限，如 4M")
        self.max_bitrate.setToolTip("例如 4M 或 6000k；留空表示不设置上限")
        self.max_bitrate.textChanged.connect(lambda: self.max_bitrate.setStyleSheet(""))
        parameters.addWidget(self.max_bitrate, 1, 3)
        parameters.setColumnStretch(1, 1)
        parameters.setColumnStretch(3, 1)
        layout.addLayout(parameters)
        self.profile.currentIndexChanged.connect(self._apply_profile)
        self.table = QTableWidget(0, 5)
        self.table.setHorizontalHeaderLabels(["视频", "编码", "状态", "进度", "结果 / 位置"])
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.verticalHeader().setVisible(False)
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.table.horizontalHeader().setSectionResizeMode(4, QHeaderView.ResizeMode.Stretch)
        self.table.setColumnWidth(1, 78)
        self.table.setColumnWidth(2, 94)
        self.table.setColumnWidth(3, 130)
        self.table.setIconSize(QSize(96, 54))
        self.table.itemSelectionChanged.connect(self._refresh_actions)
        layout.addWidget(self.table, 1)
        actions = QHBoxLayout()
        self.start_one = QPushButton("▶ 开始")
        self.pause_one = QPushButton("Ⅱ 暂停")
        self.stop_one = QPushButton("■ 停止")
        self.start_all = QPushButton("▶ 全部开始")
        self.pause_all = QPushButton("Ⅱ 全部暂停")
        self.archive_one = QPushButton("归档所选")
        buttons = (self.start_one, self.pause_one, self.stop_one,
                   self.start_all, self.pause_all, self.archive_one)
        for button in buttons:
            actions.addWidget(button)
        actions.addStretch()
        self.start_one.clicked.connect(self._start_selected)
        self.pause_one.clicked.connect(self._pause_selected)
        self.stop_one.clicked.connect(self._stop_selected)
        self.start_all.clicked.connect(self._start_everything)
        self.pause_all.clicked.connect(self._pause_everything)
        self.archive_one.clicked.connect(self._archive_selected)
        layout.addLayout(actions)
        return page

    def _settings_page(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setAlignment(Qt.AlignmentFlag.AlignTop)
        heading = QLabel("设置与日志")
        heading.setStyleSheet("font-size: 18px; font-weight: 650;")
        layout.addWidget(heading)
        form = QFormLayout()
        path_line = QHBoxLayout()
        self.output_path = QLineEdit()
        self.output_path.setPlaceholderText("输出目录")
        browse = QPushButton("浏览…")
        browse.clicked.connect(self._choose_output)
        path_line.addWidget(self.output_path, 1)
        path_line.addWidget(browse)
        form.addRow("临时输出目录", path_line)
        layout.addLayout(form)
        hint = QLabel("新加入的任务使用当前输出目录与编码选项；已有任务保留加入时的设置。")
        hint.setWordWrap(True)
        layout.addWidget(hint)
        log_row = QHBoxLayout()
        open_log = QPushButton("打开运行日志")
        export = QPushButton("导出本次日志")
        open_log.clicked.connect(lambda: QDesktopServices.openUrl(QUrl.fromLocalFile(str(self.log_path))))
        export.clicked.connect(self._export_log)
        log_row.addWidget(open_log)
        log_row.addWidget(export)
        log_row.addStretch()
        layout.addLayout(log_row)
        return page

    def _choose_output(self) -> None:
        folder = QFileDialog.getExistingDirectory(self, "选择输出目录", self.output_path.text())
        if folder:
            self.output_path.setText(folder)
            self._save_settings()

    def _apply_profile(self, _index: int = 0) -> None:
        """Load a profile into editable controls; later edits override its values."""
        profile = VIDEO_PROFILES.get(self.profile.currentData())
        self.crf.setValue(profile["crf"] if profile else DEFAULT_CRF)
        self.speed_preset.setCurrentText(profile["preset"] if profile else DEFAULT_PRESET)
        self.fps.setValue(profile["fps"] if profile and profile["fps"] else 0)
        self.max_bitrate.setText(profile["max_bitrate"] if profile else "")

    def _choose_files(self) -> None:
        paths, _ = QFileDialog.getOpenFileNames(self, "添加视频", "", "视频文件 (*.mp4 *.mkv *.avi *.mov *.wmv *.flv *.webm *.m4v *.ts *.mts *.m2ts *.3gp *.mpeg *.mpg)")
        if paths:
            self._import(Path(paths[0]), files=[Path(path) for path in paths])

    def _choose_folder(self) -> None:
        folder = QFileDialog.getExistingDirectory(self, "添加目录")
        if folder:
            self._import(Path(folder))

    def _import(self, path: Path, files: list[Path] | None = None) -> None:
        if self.importer:
            self.statusBar().showMessage("正在导入上一批文件")
            return
        try:
            self.import_settings = self._read_conversion_settings()
        except ValueError as error:
            self.statusBar().showMessage(str(error))
            self.max_bitrate.setFocus()
            return
        self.importer = ImportThread(path, self.recursive.isChecked(), self.import_settings.output_dir, files)
        self.importer.item_found.connect(self._add_task)
        self.importer.error.connect(self.statusBar().showMessage)
        self.importer.count_found.connect(lambda count: self.statusBar().showMessage(f"找到 {count} 个视频，正在读取缩略图"))
        self.importer.finished.connect(self._import_finished)
        self.add_file.setEnabled(False)
        self.add_folder.setEnabled(False)
        self.importer.start()

    def _import_finished(self) -> None:
        assert self.importer is not None
        self.importer.deleteLater()
        self.importer = None
        self.import_settings = None
        self.add_file.setEnabled(True)
        self.add_folder.setEnabled(True)
        self.statusBar().showMessage(f"导入完成，共 {len(self.tasks)} 个队列任务")

    def _output_dir(self) -> Path:
        raw = self.output_path.text().strip()
        if not raw:
            raise ValueError("请先在设置中指定输出目录")
        return Path(raw).expanduser().resolve()

    def _read_conversion_settings(self) -> ConversionSettings:
        """Validate user input before any task is added to the queue."""
        codec = "h265" if self.codec.currentIndex() == 0 else "av1"
        preset = self.speed_preset.currentText()
        resolve_encoder_preset(codec, preset)
        bitrate = self.max_bitrate.text().strip() or None
        if bitrate is not None and parse_bitrate(bitrate) is None:
            self.max_bitrate.setStyleSheet("border: 2px solid #b3261e;")
            raise ValueError("峰值码率格式无效，请输入正数及可选单位，例如 4M 或 6000k")
        return ConversionSettings(
            codec, self.crf.value(), preset, self.fps.value() or None,
            bitrate, self._output_dir(), self.auto_archive.isChecked(),
            self.preserve_source.isChecked(),
        )

    def _add_task(self, name: str, image: bytes) -> None:
        path = Path(name).resolve()
        if path in self.task_ids:
            return
        options = self.import_settings
        assert options is not None
        task = Task(
            uuid4().hex, path, options.codec, options.crf, options.preset,
            options.fps, options.max_bitrate, options.output_dir,
            options.auto_archive, options.preserve_source,
        )
        self.task_ids.add(path)
        self.tasks.append(task)
        row = self.table.rowCount()
        self.table.insertRow(row)
        self.table.setRowHeight(row, 62)
        title = QTableWidgetItem(path.name)
        title.setToolTip(str(path))
        if image:
            pixmap = QPixmap()
            if pixmap.loadFromData(image):
                title.setIcon(QIcon(pixmap))
        self.table.setItem(row, 0, title)
        for column in (1, 2, 4):
            self.table.setItem(row, column, QTableWidgetItem())
        progress = QProgressBar()
        progress.setRange(0, 100)
        progress.setValue(0)
        progress.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.table.setCellWidget(row, 3, progress)
        self._update_row(task)
        self._refresh_actions()

    def _selected(self) -> list[Task]:
        return [self.tasks[index.row()] for index in self.table.selectionModel().selectedRows()]

    def _update_row(self, task: Task) -> None:
        row = self.tasks.index(task)
        self.table.item(row, 1).setText(task.codec.upper())
        fps_text = f"上限 {task.fps:g} fps" if task.fps else "保持原帧率"
        self.table.item(row, 1).setToolTip(
            f"CRF {task.crf} · {task.preset} · {fps_text} · "
            f"码率上限 {task.max_bitrate or '不限'}"
        )
        self.table.item(row, 2).setText(task.status)
        self.table.item(row, 2).setToolTip(task.result.get("message", "") if task.result else task.status)
        progress = self.table.cellWidget(row, 3)
        assert isinstance(progress, QProgressBar)
        progress.setValue(task.progress)
        if task.result:
            output = task.result.get("archived_to") or task.result.get("output")
            self.table.item(row, 4).setText(str(output) if output else task.result.get("message", ""))
            self.table.item(row, 4).setToolTip(task.result.get("message", ""))
        self._refresh_actions()

    def _refresh_actions(self) -> None:
        if not hasattr(self, "table"):
            return
        selected = self._selected()
        resumable = {"待开始", "已暂停", "暂停中", "失败", "已停止"}
        self.start_one.setEnabled(any(t.status in resumable for t in selected))
        self.pause_one.setEnabled(any(t.status in {"待开始", "运行中", "正在排队"} for t in selected))
        self.stop_one.setEnabled(any(t.status not in FINISHED | {"归档中"} for t in selected))
        self.start_all.setEnabled(any(t.status in resumable for t in self.tasks))
        self.pause_all.setEnabled(any(t.status in {"待开始", "运行中", "正在排队"} for t in self.tasks))
        self.archive_one.setEnabled(bool(selected) and not self.active and all(
            t.status == "已完成" and t.result and t.result.get("output") for t in selected
        ))

    def _start_selected(self) -> None:
        for task in self._selected():
            self._queue_or_resume(task)
        self._schedule()

    def _start_everything(self) -> None:
        for task in self.tasks:
            self._queue_or_resume(task)
        self._schedule()

    def _queue_or_resume(self, task: Task) -> None:
        if task.status not in {"待开始", "已暂停", "暂停中", "失败", "已停止"}:
            return
        if self.active and self.active.task is task:
            self.active.control.resume()
            task.status = "运行中"
        else:
            task.result = None
            task.progress = 0
            task.ready = True
            task.status = "正在排队"
        self._update_row(task)

    def _pause_selected(self) -> None:
        for task in self._selected():
            self._pause_task(task)

    def _pause_everything(self) -> None:
        for task in self.tasks:
            self._pause_task(task)

    def _pause_task(self, task: Task) -> None:
        if self.active and self.active.task is task and task.status == "运行中":
            self.active.control.pause()
            task.status = "暂停中"
        elif task.status in {"待开始", "正在排队"}:
            task.ready = False
            task.status = "已暂停"
        self._update_row(task)

    def _stop_selected(self) -> None:
        for task in self._selected():
            if self.active and self.active.task is task:
                self.active.control.cancel()
                task.status = "正在停止"
            elif task.status not in FINISHED | {"归档中"}:
                task.ready = False
                task.status = "已停止"
            self._update_row(task)

    def _schedule(self) -> None:
        if self.active:
            return
        task = next((item for item in self.tasks if item.ready and item.status == "正在排队"), None)
        if task is None:
            self._refresh_actions()
            return
        task.ready = False
        task.status = "运行中"
        self._update_row(task)
        self._launch(TaskThread(task))

    def _launch(self, worker: TaskThread) -> None:
        self.active = worker
        worker.progress_changed.connect(self._progress)
        worker.state_changed.connect(self._state)
        worker.result_ready.connect(self._result)
        worker.finished.connect(self._worker_ended)
        worker.start()

    def _progress(self, identifier: str, percent: int) -> None:
        task = next((item for item in self.tasks if item.identifier == identifier), None)
        if task and percent >= 0:
            task.progress = max(0, min(percent, 100))
            self._update_row(task)

    def _state(self, identifier: str, state: str) -> None:
        task = next((item for item in self.tasks if item.identifier == identifier), None)
        if task and task.status != "正在停止":
            task.status = {"paused": "已暂停", "running": "运行中", "archiving": "归档中"}.get(state, task.status)
            self._update_row(task)

    def _result(self, identifier: str, result: object) -> None:
        task = next(item for item in self.tasks if item.identifier == identifier)
        assert isinstance(result, dict)
        task.result = result
        status = result["status"]
        task.status = {
            "success": "已完成", "low_saving": "已完成", "skipped": "已跳过",
            "cancelled": "已停止", "not_smaller": "未归档" if result.get("output") else "已跳过",
        }.get(status, "失败")
        if result.get("archived_to") and status in {"success", "low_saving"}:
            task.status = "已归档"
        if task.status in {"已完成", "已归档", "未归档"}:
            task.progress = 100
        self._update_row(task)
        self.statusBar().showMessage(f"{task.source.name}：{task.status} — {result.get('message', '')}")

    def _worker_ended(self) -> None:
        assert self.active is not None
        self.active.deleteLater()
        self.active = None
        self._refresh_actions()
        QTimer.singleShot(0, self._schedule_next)

    def _schedule_next(self) -> None:
        self._schedule_archive()
        self._schedule()

    def _archive_selected(self) -> None:
        selected = self._selected()
        if not selected or self.active:
            return
        # Serial archiving avoids collisions and makes the queue state truthful.
        for task in selected:
            if task.status == "已完成":
                task.ready = True
                task.status = "待归档"
                self._update_row(task)
        self._schedule_archive()

    def _schedule_archive(self) -> None:
        if self.active:
            return
        task = next((item for item in self.tasks if item.ready and item.status == "待归档"), None)
        if task is None:
            return
        task.ready = False
        task.status = "归档中"
        self._update_row(task)
        self._launch(TaskThread(task, archive_only=True))

    def _export_log(self) -> None:
        try:
            path = export_log(self.log_path)
        except OSError as error:
            self.statusBar().showMessage(f"导出日志失败：{error}")
            return
        self.statusBar().showMessage(f"日志已导出：{path}")

    def _save_settings(self) -> None:
        try:
            save_settings({
                "output_dir": self.output_path.text().strip(),
                "codec": "h265" if self.codec.currentIndex() == 0 else "av1",
                "profile": self.profile.currentData(),
                "crf": self.crf.value(),
                "preset": self.speed_preset.currentText(),
                "fps": self.fps.value(),
                "max_bitrate": self.max_bitrate.text().strip(),
                "auto_archive": self.auto_archive.isChecked(),
                "preserve_source": self.preserve_source.isChecked(),
            })
        except OSError as error:
            LOG.exception("Cannot save settings")
            self.statusBar().showMessage(f"设置保存失败：{error}")

    def closeEvent(self, event: QCloseEvent) -> None:
        if self.active:
            choice = QMessageBox.question(self, "退出程序", "当前任务仍在运行。停止任务并退出？")
            if choice != QMessageBox.StandardButton.Yes:
                event.ignore()
                return
            self.active.control.cancel()
            if not self.active.wait(15000):
                event.ignore()
                self.statusBar().showMessage("正在等待 FFmpeg 结束，请稍后重试退出")
                return
        if self.importer:
            self.importer.requestInterruption()
            if not self.importer.wait(10000):
                event.ignore()
                self.statusBar().showMessage("正在等待视频预览读取结束，请稍后重试退出")
                return
        self._save_settings()
        super().closeEvent(event)


def main() -> None:
    """Start the Qt application; FFmpeg processes run in worker threads."""
    app = QApplication(sys.argv)
    try:
        log_path = setup_logging()
    except OSError as error:
        QMessageBox.critical(None, "无法启动", f"无法创建程序日志目录：{error}")
        return
    window = MainWindow(log_path)
    window.show()
    sys.exit(app.exec())
