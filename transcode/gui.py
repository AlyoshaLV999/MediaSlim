"""PySide6 desktop queue for the existing FFmpeg transcoder."""
from __future__ import annotations

import logging
import math
import subprocess
import sys
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from uuid import uuid4

from PySide6.QtCore import QThread, Qt, QTimer, Signal, QUrl, QSize
from PySide6.QtGui import QCloseEvent, QDesktopServices, QIcon, QKeySequence, QPixmap, QResizeEvent, QShortcut
from PySide6.QtWidgets import (
    QApplication, QBoxLayout, QButtonGroup, QCheckBox, QComboBox, QDoubleSpinBox, QFileDialog, QGroupBox, QHBoxLayout,
    QLabel, QLineEdit, QMainWindow, QMessageBox, QPushButton, QToolButton,
    QScrollArea, QSpinBox, QStackedWidget, QTableWidget, QTableWidgetItem, QTextBrowser, QVBoxLayout,
    QWidget, QHeaderView, QAbstractItemView,
)

from .archive import archive_transcoded_videos
from .audio_panel import AudioPanel
from .compression_advice import build_compression_advice
try:
    from .compare_view import ComparePanel
    COMPARE_AVAILABLE = True
except ImportError as error:
    if error.name not in {"PySide6.QtMultimedia", "PySide6.QtMultimediaWidgets"}:
        raise
    COMPARE_AVAILABLE = False

    class ComparePanel(QWidget):
        """Keep the existing queue usable when optional Qt Multimedia is absent."""

        fullscreen_requested = Signal()

        def __init__(self) -> None:
            super().__init__()
            self.source_path: Path | None = None
            self.output_path: Path | None = None
            self.is_audio = False
            self.status = QLabel("音视频对比需要完整的 PySide6 QtMultimedia 组件。")
            self.status.setWordWrap(True)
            self.fullscreen_button = QPushButton("全屏不可用")
            self.fullscreen_button.setEnabled(False)
            layout = QVBoxLayout(self)
            layout.addWidget(self.status)
            layout.addStretch()

        def load_pair(self, source: Path, output: Path, fps: float | None = None) -> None:
            self.status.setText("音视频对比需要完整的 PySide6 QtMultimedia 组件。")

        def pause(self) -> None:
            pass

        def clear(self) -> None:
            pass

        def shutdown(self) -> None:
            pass
from .core import (
    DEFAULT_CRF, DEFAULT_PRESET, VIDEO_PROFILES, collect_videos,
    ensure_tools, is_target_codec, parse_bitrate, resolve_encoder_preset,
)
from .media_info import VideoInfo, media_badges, probe_media
from .process import ProcessControl, transcode_video
from .presets import METHOD_PRESETS
from .guide import REFERENCE_FFMPEG_VERSION, guide_markdown
from .output_view import OutputPanel
from .parallel_controls import parallelism_controls
from .queue_outcome import QueueOutcomeWidget
from .queue_state import load_queue, media_fields, save_queue, saved_result
from .resume import checkpoint_directory, checkpoint_progress, checkpoint_media_seconds, discard_checkpoint
from .video_cell import VideoCellDelegate
from .settings import data_directory, export_log, load_settings, save_settings, setup_logging

LOG = logging.getLogger(__name__)
FINISHED = {"已完成", "已归档", "已跳过", "未归档", "失败", "已停止", "输出已删除"}


@dataclass
class Task:
    """A queue item owns a snapshot of settings taken when it was added."""

    identifier: str
    source: Path
    codec: str
    encoder: str
    crf: int
    preset: str
    fps: float | None
    max_bitrate: str | None
    output_dir: Path
    auto_archive: bool
    preserve_source: bool
    media: VideoInfo = VideoInfo()
    ready: bool = False
    status: str = "待开始"
    progress: int = 0
    elapsed_seconds: float = 0.0
    remaining_seconds: float | None = None
    encode_speed: float = 0.0
    output_bitrate_bps: float = 0.0
    result: dict | None = None


@dataclass(frozen=True)
class ConversionSettings:
    """Validated options captured before an asynchronous import begins."""

    codec: str
    encoder: str
    crf: int
    preset: str
    fps: float | None
    max_bitrate: str | None
    output_dir: Path
    auto_archive: bool
    preserve_source: bool


class ImportThread(QThread):
    """Discover videos and decode preview frames without blocking Qt's event loop."""

    item_found = Signal(str, bytes, object)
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
                info = probe_media(video)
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
                self.item_found.emit(str(video), image, info)
        except (OSError, ValueError) as error:
            self.error.emit(f"扫描失败：{error}")
            LOG.exception("Import failed: %s", self.path)


class TaskThread(QThread):
    """Run one transcoding or archiving operation and emit only Qt signals."""

    progress_changed = Signal(str, int, float, float, float, float)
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
        initial_media_seconds = 0.0

        def progress(value: float | None, media_seconds: float, elapsed: float,
                     output_bitrate: float) -> None:
            processed = max(0.0, media_seconds - initial_media_seconds)
            speed = processed / elapsed if elapsed > 0 else 0.0
            duration = task.media.duration_seconds
            remaining = ((duration - media_seconds) / speed
                         if duration and duration > media_seconds and speed > 0 else -1.0)
            self.progress_changed.emit(task.identifier,
                                       -1 if value is None else int(value),
                                       elapsed, speed, remaining, output_bitrate)

        try:
            if self.archive_only:
                assert task.result is not None
                result = archive_transcoded_videos([dict(task.result)], task.preserve_source)[0]
            else:
                initial_media_seconds = checkpoint_media_seconds("video", task.identifier)
                ensure_tools(task.codec, task.encoder)
                source_stat = task.source.stat()
                task.output_dir.mkdir(parents=True, exist_ok=True)
                result = transcode_video(
                    task.source, task.codec, task.crf, task.preset, task.fps,
                    task.max_bitrate, task.output_dir, "force", False, 0.03,
                    progress_callback=progress, control=self.control, encoder=task.encoder,
                    checkpoint_id=task.identifier,
                )
                result["source_identity"] = (
                    source_stat.st_dev, source_stat.st_ino,
                    source_stat.st_size, source_stat.st_mtime_ns,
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
        self.active: dict[str, TaskThread] = {}
        self.importer: ImportThread | None = None
        self.import_settings: ConversionSettings | None = None
        self.compare_fullscreen = False
        self.was_maximized = False
        self.skip_matching_codec = False
        self._closing = False
        self.setWindowTitle("视频转码")
        self.resize(1120, 690)
        self.setMinimumSize(780, 500)
        self._build_ui()
        self._loading_queue = False
        self._queue_save_timer = QTimer(self)
        self._queue_save_timer.setSingleShot(True)
        self._queue_save_timer.setInterval(750)
        self._queue_save_timer.timeout.connect(self._save_queue)
        self.audio_panel.queue_changed.connect(self._queue_changed)
        try:
            settings = load_settings()
        except (OSError, ValueError) as error:
            settings = {}
            LOG.warning("Settings unavailable: %s", error)
            self.statusBar().showMessage(f"无法读取设置，使用默认值：{error}")
        self.output_path.setText(str(
            settings.get("output_dir") or settings.get("audio_output_dir")
            or data_directory() / "output"
        ))
        self.codec.button(1 if settings.get("codec") == "av1" else 0).setChecked(True)
        saved_method = str(settings.get("method", "cpu-balanced"))
        self.method_buttons[saved_method if saved_method in METHOD_PRESETS else "cpu-balanced"].setChecked(True)
        self._apply_method()
        profile_index = self.profile.findData(settings.get("profile"))
        self.profile.setCurrentIndex(max(profile_index, 0))
        self._restore_quality(settings.get("crf", self.crf.value()))
        preset_index = self.speed_preset.findText(str(settings.get("preset", self.speed_preset.currentText())))
        self.speed_preset.setCurrentIndex(
            preset_index if preset_index >= 0 else self.speed_preset.findText(DEFAULT_PRESET)
        )
        try:
            saved_fps = float(settings.get("fps") or 0)
            if math.isfinite(saved_fps) and 0 <= saved_fps <= 240:
                self._set_fps(saved_fps)
        except (TypeError, ValueError, OverflowError):
            LOG.warning("Invalid stored FPS; using profile default")
        self._set_bitrate(str(settings.get("max_bitrate") or ""))
        self.auto_archive.setChecked(
            settings.get("archive_behavior") == "replace_smaller"
            and settings.get("auto_archive") is True
        )
        self.skip_matching.setChecked(bool(settings.get("skip_matching_codec", False)))
        saved_parallelism = settings.get("video_max_parallel_tasks", 1)
        self.max_parallel_tasks.setValue(
            saved_parallelism if isinstance(saved_parallelism, int) and not isinstance(saved_parallelism, bool)
            else 1
        )
        self.audio_panel.restore_settings(settings)
        self.auto_archive.toggled.connect(self._save_settings)
        self.max_parallel_tasks.valueChanged.connect(self._parallelism_changed)
        self.audio_panel.settings_changed.connect(self._save_settings)
        self._restore_queue()
        self._refresh_actions()
        self._refresh_advice()

    def _queue_changed(self) -> None:
        if not self._loading_queue and not self._queue_save_timer.isActive():
            self._queue_save_timer.start()

    def _save_queue(self) -> bool:
        """Persist both queues before discarding any completed checkpoint."""
        try:
            save_queue([asdict(task) for task in self.tasks], self.audio_panel.export_queue())
        except (OSError, TypeError, ValueError) as error:
            LOG.exception("Cannot save task queues")
            self.statusBar().showMessage(f"保存任务队列失败：{error}")
            return False
        for kind, tasks in (("video", self.tasks), ("audio", self.audio_panel.tasks)):
            current_ids = {task.identifier for task in tasks}
            for task in tasks:
                if task.status in {"已完成", "已归档", "已跳过", "未归档"}:
                    try:
                        discard_checkpoint(kind, task.identifier)
                    except OSError as error:
                        LOG.warning("Cannot remove completed checkpoint %s: %s", task.identifier, error)
            checkpoint_root = data_directory() / "checkpoints" / kind
            if checkpoint_root.is_dir():
                for directory in checkpoint_root.iterdir():
                    if directory.is_dir() and directory.name not in current_ids:
                        try:
                            discard_checkpoint(kind, directory.name)
                        except (OSError, ValueError) as error:
                            LOG.warning("Cannot remove abandoned checkpoint %s: %s", directory, error)
        return True

    def _restore_queue(self) -> None:
        """Recreate saved rows while treating interrupted workers as paused tasks."""
        try:
            video, audio = load_queue()
        except (OSError, ValueError) as error:
            LOG.warning("Cannot restore queues: %s", error)
            self.statusBar().showMessage(f"无法读取已保存队列：{error}")
            return
        self._loading_queue = True
        try:
            for record in video:
                try:
                    if not isinstance(record, dict):
                        raise ValueError("任务记录不是对象")
                    identifier = record["identifier"]
                    checkpoint_directory("video", identifier)
                    source = Path(record["source"])
                    output_dir = Path(record["output_dir"])
                    codec = record["codec"]
                    encoder = record["encoder"]
                    crf = record["crf"]
                    preset = record["preset"]
                    fps = record.get("fps")
                    max_bitrate = record.get("max_bitrate")
                    if (not isinstance(codec, str) or not isinstance(encoder, str)
                            or not isinstance(crf, int) or isinstance(crf, bool)
                            or not isinstance(preset, str)
                            or fps is not None and (not isinstance(fps, (int, float)) or not math.isfinite(fps))
                            or max_bitrate is not None and (not isinstance(max_bitrate, str)
                                                            or parse_bitrate(max_bitrate) is None)):
                        raise ValueError("视频转换参数无效")
                    resolve_encoder_preset(codec, preset, encoder)
                    if source in self.task_ids:
                        continue
                    status = record.get("status")
                    if status in {"已归档", "已跳过"}:
                        continue
                    if status not in FINISHED | {"待开始", "已暂停"}:
                        status = "已暂停"
                    restored_result = saved_result(record.get("result"))
                    if (record.get("status") in {"归档中", "待归档"}
                            and restored_result and restored_result.get("output")
                            and restored_result["output"].is_file()):
                        status = "已完成"
                    saved_progress = checkpoint_progress("video", identifier)
                    if status in {"失败", "已停止"} and saved_progress:
                        status = "已暂停"
                    task = Task(
                        identifier, source, codec, encoder, crf, preset, fps, max_bitrate,
                        output_dir, record.get("auto_archive") is True,
                        record.get("preserve_source") is True,
                        media=VideoInfo(**media_fields(record.get("media"), VideoInfo)),
                        status=status,
                        progress=max(0, min(100, int(record.get("progress", 0)))),
                        result=restored_result,
                    )
                    if status in {"已暂停", "失败", "已停止"}:
                        task.progress = saved_progress
                        if status == "已暂停":
                            task.result = None
                    self._insert_task(task)
                except (KeyError, TypeError, ValueError, OSError) as error:
                    LOG.warning("Skipping invalid saved video task: %s", error)
            self.audio_panel.restore_queue(audio)
        finally:
            self._loading_queue = False
        self._sync_output_sources()
        self._refresh_comparison_pairs()
        if self.tasks or self.audio_panel.tasks:
            self.statusBar().showMessage("已恢复音视频任务队列；点击开始可续做未完成的转换")
        if len(self.tasks) + len(self.audio_panel.tasks) < len(video) + len(audio):
            self._queue_changed()

    def _build_ui(self) -> None:
        host = QWidget()
        outer = QHBoxLayout(host)
        outer.setContentsMargins(8, 8, 8, 8)
        outer.setSpacing(8)
        nav = QVBoxLayout()
        brand = QLabel("视频转码")
        brand.setStyleSheet("font-size: 17px; font-weight: 650; padding: 8px 4px;")
        nav.addWidget(brand)
        tasks_button = QPushButton("视频队列")
        audio_button = QPushButton("音频任务")
        output_button = QPushButton("输出")
        compare_button = QPushButton("音视频对比")
        settings_button = QPushButton("设置与日志")
        guide_button = QPushButton("参数指南")
        tasks_button.setCheckable(True)
        audio_button.setCheckable(True)
        output_button.setCheckable(True)
        compare_button.setCheckable(True)
        settings_button.setCheckable(True)
        guide_button.setCheckable(True)
        tasks_button.setChecked(True)
        tasks_button.clicked.connect(lambda: self.pages.setCurrentIndex(0))
        audio_button.clicked.connect(lambda: self.pages.setCurrentIndex(5))
        output_button.clicked.connect(lambda: self.pages.setCurrentIndex(1))
        compare_button.clicked.connect(lambda: self.pages.setCurrentIndex(2))
        settings_button.clicked.connect(lambda: self.pages.setCurrentIndex(3))
        guide_button.clicked.connect(lambda: self.pages.setCurrentIndex(4))
        nav.addWidget(tasks_button)
        nav.addWidget(audio_button)
        nav.addWidget(output_button)
        nav.addWidget(compare_button)
        nav.addWidget(guide_button)
        nav.addStretch()
        nav.addWidget(settings_button)
        nav_host = QWidget()
        nav_host.setFixedWidth(128)
        nav_host.setLayout(nav)
        self.nav_host = nav_host
        outer.addWidget(nav_host)
        self.pages = QStackedWidget()
        self.pages.addWidget(self._task_page())
        self.output_panel = OutputPanel()
        self.output_path = self.output_panel.output_path
        self.output_panel.directory_changed.connect(self._apply_output_directory)
        self.output_panel.file_deleting.connect(self._release_comparison_file)
        self.output_panel.file_deleted.connect(self._output_deleted)
        self.output_panel.compare_requested.connect(self._open_comparison)
        self.output_panel.status_message.connect(self.statusBar().showMessage)
        self.pages.addWidget(self.output_panel)
        self.compare_panel = ComparePanel()
        self.compare_panel.fullscreen_requested.connect(self._toggle_compare_fullscreen)
        self.pages.addWidget(self.compare_panel)
        self.pages.addWidget(self._settings_page())
        self.pages.addWidget(self._guide_page())
        self.audio_panel = AudioPanel(self.output_panel.directory)
        self.audio_panel.status_message.connect(self.statusBar().showMessage)
        self.audio_panel.sources_changed.connect(self._sync_output_sources)
        self.audio_panel.activity_changed.connect(self._sync_output_busy)
        self.audio_panel.output_changed.connect(self._refresh_comparison_pairs)
        self.audio_panel.queue_changed.connect(self._refresh_comparison_pairs)
        self.pages.addWidget(self.audio_panel)
        escape = QShortcut(QKeySequence("Escape"), self)
        escape.activated.connect(self._leave_compare_fullscreen)
        def navigate(index: int) -> None:
            tasks_button.setChecked(index == 0)
            audio_button.setChecked(index == 5)
            output_button.setChecked(index == 1)
            compare_button.setChecked(index == 2)
            settings_button.setChecked(index == 3)
            guide_button.setChecked(index == 4)
            if index == 1:
                self.output_panel.schedule_refresh()
            if index != 2:
                self.compare_panel.pause()
        self.pages.currentChanged.connect(navigate)
        outer.addWidget(self.pages, 1)
        self.setCentralWidget(host)
        self.statusBar().showMessage("添加视频或目录，选择任务后开始")
        self.setStyleSheet("""
            QMainWindow, QWidget { background: #f6f8fb; color: #17212d; }
            QGroupBox { background: #fff; border: 1px solid #8996a6;
                        border-radius: 6px; margin-top: 11px; padding-top: 7px;
                        font-weight: 600; }
            QGroupBox::title { subcontrol-origin: margin; left: 12px; padding: 0 5px; }
            QPushButton, QToolButton { min-height: 28px; padding: 2px 9px; background: #fff;
                          border: 1px solid #8291a3; border-radius: 5px; }
            QToolButton { min-height: 0px; padding: 0; }
            QPushButton:hover, QToolButton:hover { background: #e4edf8; }
            QPushButton:pressed, QToolButton:pressed { background: #c8dcf3; }
            QPushButton:checked { color: #fff; background: #20549a; border-color: #20549a; }
            QPushButton:disabled, QToolButton:disabled { color: #526070; background: #e6e9ed; border-color: #a2aab3; }
            QLineEdit, QComboBox, QSpinBox, QDoubleSpinBox, QTableWidget, QTextBrowser {
                background: #fff; color: #17212d; border: 1px solid #8291a3; border-radius: 4px;
            }
            QPushButton:focus, QToolButton:focus, QLineEdit:focus, QComboBox:focus, QSpinBox:focus,
            QDoubleSpinBox:focus, QTableWidget:focus { border: 2px solid #20549a; }
            QTableWidget { gridline-color: #a8abb0; }
        """)

    def _task_page(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(6, 2, 6, 2)
        layout.setSpacing(8)
        heading = QLabel("视频队列")
        heading.setStyleSheet("font-size: 18px; font-weight: 650;")
        layout.addWidget(heading)
        source_row = QHBoxLayout()
        self.add_file = QPushButton("＋ 添加视频")
        self.add_folder = QPushButton("＋ 添加目录")
        self.recursive = QCheckBox("包括子目录")
        self.skip_matching = QPushButton("跳过同编码")
        self.skip_matching.setCheckable(True)
        self.skip_matching.setToolTip(
            "启用后自动跳过源视频与目标编码相同的任务；关闭后正常转码。"
        )
        self.auto_archive = QPushButton("自动归档")
        self.auto_archive.setCheckable(True)
        self.auto_archive.setToolTip(
            "加入队列时保存此选项；转码后若文件更小则替换源视频，"
            "否则删除转码结果并保留源视频。"
        )
        self.max_parallel_tasks = QSpinBox()
        self.max_parallel_tasks.setRange(1, 16)
        self.max_parallel_tasks.setValue(1)
        self.max_parallel_tasks.setToolTip("最多同时运行的视频转码或归档任务；默认 1 个")
        self.max_parallel_tasks.setAccessibleName("视频队列最大并发数")
        self.add_file.clicked.connect(self._choose_files)
        self.add_folder.clicked.connect(self._choose_folder)
        self.skip_matching.toggled.connect(self._set_skip_matching_codec)
        for widget in (self.add_file, self.add_folder, self.recursive,
                       self.skip_matching, self.auto_archive, QLabel("最大并发数"),
                       parallelism_controls(self.max_parallel_tasks)):
            source_row.addWidget(widget)
        source_row.addStretch()
        layout.addLayout(source_row)
        controls = QWidget()
        controls_layout = QVBoxLayout(controls)
        controls_layout.setContentsMargins(0, 0, 2, 0)
        controls_layout.setSpacing(6)
        encoding = QGroupBox("编码格式与方案")
        encoding_layout = QVBoxLayout(encoding)
        encoding_layout.setSpacing(6)
        format_row = QHBoxLayout()
        format_row.setSpacing(6)
        format_row.addWidget(QLabel("格式"))
        self.codec = QButtonGroup(self)
        for identifier, label in ((0, "H.265 · MP4"), (1, "AV1 · MP4")):
            button = QPushButton(label)
            button.setCheckable(True)
            self.codec.addButton(button, identifier)
            format_row.addWidget(button)
        self.codec.button(0).setChecked(True)
        self.codec.idClicked.connect(self._apply_method)
        format_row.addSpacing(10)
        format_row.addWidget(QLabel("内容场景"))
        self.profile = QComboBox()
        self.profile.addItem("默认（原帧率）", None)
        for key in sorted(VIDEO_PROFILES):
            self.profile.addItem(key, key)
        self.profile.setFixedWidth(155)
        format_row.addWidget(self.profile)
        format_row.addStretch()
        encoding_layout.addLayout(format_row)
        method_row = QHBoxLayout()
        method_row.setSpacing(6)
        method_row.addWidget(QLabel("编码方案"))
        self.method = QButtonGroup(self)
        self.method_buttons: dict[str, QPushButton] = {}
        for identifier, (key, preset) in enumerate(METHOD_PRESETS.items()):
            button = QPushButton(preset.label)
            button.setCheckable(True)
            button.setProperty("method", key)
            button.setToolTip(preset.description)
            self.method.addButton(button, identifier)
            self.method_buttons[key] = button
            method_row.addWidget(button)
        self.method_buttons["cpu-balanced"].setChecked(True)
        self.method.idClicked.connect(self._apply_method)
        method_row.addStretch()
        encoding_layout.addLayout(method_row)
        controls_layout.addWidget(encoding)

        tuning = QGroupBox("画质与压缩限制")
        tuning_layout = QVBoxLayout(tuning)
        tuning_layout.setSpacing(6)
        quality_row = QHBoxLayout()
        quality_row.setSpacing(6)
        self.quality_label = QLabel("质量 CRF")
        quality_row.addWidget(self.quality_label)
        self.crf = QSpinBox()
        self.crf.setRange(0, 63)
        self.crf.setValue(DEFAULT_CRF)
        self.crf.setButtonSymbols(QSpinBox.ButtonSymbols.NoButtons)
        self.crf.setFixedSize(48, 40)
        self.crf.setAlignment(Qt.AlignmentFlag.AlignCenter)
        quality_row.addWidget(self.crf)
        quality_steps = QVBoxLayout()
        quality_steps.setSpacing(0)
        for attribute, arrow, hint, action in (
            ("quality_up", Qt.ArrowType.UpArrow, "增加 CRF/CQ 数值", self.crf.stepUp),
            ("quality_down", Qt.ArrowType.DownArrow, "降低 CRF/CQ 数值", self.crf.stepDown),
        ):
            button = QToolButton()
            button.setArrowType(arrow)
            button.setFixedSize(26, 20)
            button.setToolTip(hint)
            button.setAccessibleName(hint)
            button.clicked.connect(action)
            setattr(self, attribute, button)
            quality_steps.addWidget(button)
        quality_row.addLayout(quality_steps)
        self.crf.valueChanged.connect(self._update_quality_buttons)
        self._update_quality_buttons()
        quality_row.addSpacing(10)
        quality_row.addWidget(QLabel("编码速度"))
        self.speed_preset = QComboBox()
        self.speed_preset.addItems([
            "ultrafast", "superfast", "veryfast", "faster", "fast",
            "medium", "slow", "slower", "veryslow",
        ])
        self.speed_preset.setCurrentText(DEFAULT_PRESET)
        self.speed_preset.setFixedWidth(112)
        quality_row.addWidget(self.speed_preset)
        quality_row.addStretch()
        tuning_layout.addLayout(quality_row)

        fps_row = QHBoxLayout()
        fps_row.setSpacing(6)
        fps_row.addWidget(QLabel("帧率上限"))
        self.fps_choices = QButtonGroup(self)
        for identifier, label in ((0, "原帧率"), (24, "24"), (30, "30"), (60, "60"), (-2, "自定义")):
            button = QPushButton(label)
            button.setCheckable(True)
            self.fps_choices.addButton(button, identifier)
            fps_row.addWidget(button)
        self.fps = QDoubleSpinBox()
        self.fps.setRange(1, 240)
        self.fps.setDecimals(2)
        self.fps.setFixedWidth(82)
        self.fps.setValue(48)
        self.fps.setToolTip("仅当源帧率更高时降低帧率")
        self.fps.setVisible(False)
        fps_row.addWidget(self.fps)
        fps_row.addStretch()
        self.fps_choices.button(0).setChecked(True)
        self.fps_choices.idClicked.connect(self._select_fps)
        tuning_layout.addLayout(fps_row)

        bitrate_row = QHBoxLayout()
        bitrate_row.setSpacing(6)
        bitrate_row.addWidget(QLabel("峰值码率"))
        self.bitrate_choices = QButtonGroup(self)
        for identifier, label in ((0, "不限"), (2, "2M"), (4, "4M"), (6, "6M"), (-2, "自定义")):
            button = QPushButton(label)
            button.setCheckable(True)
            self.bitrate_choices.addButton(button, identifier)
            bitrate_row.addWidget(button)
        self.max_bitrate = QLineEdit()
        self.max_bitrate.setFixedWidth(90)
        self.max_bitrate.setPlaceholderText("如 4.5M")
        self.max_bitrate.setToolTip("正数及可选 k/M/G 单位；留空即不限")
        self.max_bitrate.textChanged.connect(lambda: self.max_bitrate.setStyleSheet(""))
        self.max_bitrate.setVisible(False)
        bitrate_row.addWidget(self.max_bitrate)
        bitrate_row.addStretch()
        self.bitrate_choices.button(0).setChecked(True)
        self.bitrate_choices.idClicked.connect(self._select_bitrate)
        tuning_layout.addLayout(bitrate_row)
        self.tuning_advice_layout = QBoxLayout(QBoxLayout.Direction.LeftToRight)
        self.tuning_advice_layout.setSpacing(8)
        self.tuning_advice_layout.addWidget(tuning, 3)
        advice = QGroupBox("建议 · 选中视频")
        advice.setMinimumWidth(220)
        advice_layout = QVBoxLayout(advice)
        advice_layout.setContentsMargins(10, 16, 10, 8)
        advice_layout.setSpacing(6)
        self.advice_source = QLabel()
        self.advice_source.setWordWrap(True)
        self.advice_source.setTextFormat(Qt.TextFormat.PlainText)
        self.advice_source.setStyleSheet("font-weight: 600; color: #17212d;")
        self.advice_recommendation = QLabel()
        self.advice_recommendation.setWordWrap(True)
        self.advice_recommendation.setTextFormat(Qt.TextFormat.PlainText)
        self.advice_expectation = QLabel()
        self.advice_expectation.setWordWrap(True)
        self.advice_expectation.setTextFormat(Qt.TextFormat.PlainText)
        self.advice_expectation.setStyleSheet("color: #34465a;")
        advice_heading = QLabel("建议设置")
        advice_heading.setStyleSheet("font-weight: 600; color: #17212d;")
        expectation_heading = QLabel("体积与画质预期")
        expectation_heading.setStyleSheet("font-weight: 600; color: #17212d;")
        for widget in (self.advice_source, advice_heading, self.advice_recommendation,
                       expectation_heading, self.advice_expectation):
            advice_layout.addWidget(widget)
        advice_layout.addStretch()
        self.tuning_advice_layout.addWidget(advice, 2)
        controls_layout.addLayout(self.tuning_advice_layout)

        controls_scroll = QScrollArea()
        controls_scroll.setWidgetResizable(True)
        controls_scroll.setMaximumHeight(300)
        controls_scroll.setMinimumHeight(150)
        controls_scroll.setWidget(controls)
        layout.addWidget(controls_scroll)
        self.profile.currentIndexChanged.connect(self._apply_profile)
        self.table = QTableWidget(0, 5)
        self.table.setHorizontalHeaderLabels(["序号", "视频", "状态", "进度 / 结果位置", ""])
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
        self.table.setIconSize(QSize(96, 54))
        self.table.setItemDelegateForColumn(1, VideoCellDelegate(self.table))
        self.table.itemSelectionChanged.connect(self._refresh_actions)
        self.table.itemSelectionChanged.connect(self._refresh_advice)
        for signal in (
            self.codec.idClicked, self.method.idClicked, self.profile.currentIndexChanged,
            self.crf.valueChanged, self.speed_preset.currentIndexChanged,
            self.fps_choices.idClicked, self.fps.valueChanged,
            self.bitrate_choices.idClicked, self.max_bitrate.textChanged,
        ):
            signal.connect(self._refresh_advice)
        layout.addWidget(self.table, 1)
        actions = QHBoxLayout()
        self.start_one = QPushButton("▶ 开始")
        self.pause_one = QPushButton("Ⅱ 暂停")
        self.stop_one = QPushButton("■ 停止")
        self.start_all = QPushButton("▶ 全部开始")
        self.pause_all = QPushButton("Ⅱ 全部暂停")
        self.archive_one = QPushButton("归档所选")
        self.remove_all = QPushButton("移除全部")
        buttons = (self.start_one, self.pause_one, self.stop_one,
                   self.start_all, self.pause_all, self.archive_one, self.remove_all)
        for button in buttons:
            actions.addWidget(button)
        actions.addStretch()
        self.start_one.clicked.connect(self._start_selected)
        self.pause_one.clicked.connect(self._pause_selected)
        self.stop_one.clicked.connect(self._stop_selected)
        self.start_all.clicked.connect(self._start_everything)
        self.pause_all.clicked.connect(self._pause_everything)
        self.archive_one.clicked.connect(self._archive_selected)
        self.remove_all.clicked.connect(self._remove_all_tasks)
        layout.addLayout(actions)
        return page

    def _settings_page(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setAlignment(Qt.AlignmentFlag.AlignTop)
        heading = QLabel("设置与日志")
        heading.setStyleSheet("font-size: 18px; font-weight: 650;")
        layout.addWidget(heading)
        hint = QLabel("输出目录可在“输出”页修改。新加入的任务使用当前目录与编码选项；已有任务保留加入时的设置。")
        hint.setWordWrap(True)
        layout.addWidget(hint)
        version = QLabel(f"参考 FFmpeg 版本（用户提供）：{REFERENCE_FFMPEG_VERSION}\n实际可用编码器仍取决于运行时 FFmpeg 与显卡驱动。")
        version.setWordWrap(True)
        layout.addWidget(version)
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

    def _guide_page(self) -> QWidget:
        """Show the local encoding guide inside the existing navigation stack."""
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setSpacing(8)
        title = QLabel("参数与压缩指南")
        title.setStyleSheet("font-size: 18px; font-weight: 650;")
        layout.addWidget(title)
        browser = QTextBrowser()
        browser.setOpenExternalLinks(True)
        browser.document().setDefaultStyleSheet(
            "h1 { color: #17212d; margin-bottom: 10px; } "
            "h2 { color: #20549a; margin-top: 18px; margin-bottom: 7px; } "
            "table { border: 1px solid #8996a6; margin: 8px 0; } "
            "th, td { border: 1px solid #a8abb0; padding: 6px; } "
            "p, li { margin-bottom: 6px; }"
        )
        browser.setMarkdown(guide_markdown())
        layout.addWidget(browser)
        return page

    def _output_deleted(self, path: Path) -> None:
        """Keep queue results in sync when the output page removes a file."""
        for task in self.tasks:
            if task.result and path in (task.result.get("output"), task.result.get("archived_to")):
                task.result["output"] = None
                task.result["archived_to"] = None
                task.result["message"] = "输出文件已从输出目录删除"
                task.status = "输出已删除"
                self._update_row(task)
        self.audio_panel.output_deleted(path)
        self._refresh_comparison_pairs()

    def _release_comparison_file(self, path: Path) -> None:
        if self.compare_panel.output_path == path:
            self.compare_panel.clear()
            self.compare_panel.status.setText("对比文件已关闭，请重新选择一组文件。")

    def _refresh_comparison_pairs(self) -> None:
        pairs: dict[Path, Path] = {}
        for task in self.tasks:
            output = None
            if task.result:
                candidates = (task.result.get("output"), task.result.get("archived_to"))
                output = next((path for path in candidates if isinstance(path, Path) and path.is_file()), None)
            if (isinstance(output, Path) and output.is_file() and task.source.is_file()
                    and output != task.source):
                pairs[output] = task.source
        for task in self.audio_panel.tasks:
            if (task.output is not None and task.status == "已完成" and
                    task.output.is_file() and task.source.is_file() and
                    task.output != task.source):
                pairs[task.output] = task.source
        if (self.compare_panel.is_audio and self.compare_panel.output_path is not None and
                pairs.get(self.compare_panel.output_path) != self.compare_panel.source_path):
            self.compare_panel.clear()
            self.compare_panel.status.setText("音频任务已变更，对比播放已关闭。")
        self.output_panel.set_pairs(pairs if COMPARE_AVAILABLE else {})

    def _open_comparison(self, source: Path, output: Path) -> None:
        video_task = next((item for item in self.tasks if item.source == source and
                           item.result and output in (item.result.get("output"),
                                                      item.result.get("archived_to"))), None)
        audio_task = next((item for item in self.audio_panel.tasks if
                           item.source == source and item.output == output and
                           item.status == "已完成"), None)
        if (not (video_task or audio_task) or not source.is_file() or not output.is_file()
                or not COMPARE_AVAILABLE):
            self.statusBar().showMessage("源文件或转换后文件已不存在，请刷新输出页")
            self._refresh_comparison_pairs()
            return
        self.compare_panel.load_pair(source, output, video_task.media.fps if video_task else None)
        self.pages.setCurrentIndex(2)

    def _toggle_compare_fullscreen(self) -> None:
        if not self.compare_fullscreen:
            self.was_maximized = self.isMaximized()
            self.compare_fullscreen = True
            self.nav_host.hide()
            self.statusBar().hide()
            self.showFullScreen()
            self.compare_panel.fullscreen_button.setText("退出全屏")
        else:
            self.compare_fullscreen = False
            if self.was_maximized:
                self.showMaximized()
            else:
                self.showNormal()
            self.nav_host.show()
            self.statusBar().show()
            self.compare_panel.fullscreen_button.setText("⛶ 全屏")

    def _leave_compare_fullscreen(self) -> None:
        if self.compare_fullscreen:
            self._toggle_compare_fullscreen()

    def _codec_name(self) -> str:
        return "av1" if self.codec.checkedId() == 1 else "h265"

    def _method_key(self) -> str:
        button = self.method.checkedButton()
        return str(button.property("method")) if button else "cpu-balanced"

    def _apply_method(self, _identifier: int = 0) -> None:
        """Use a codec-specific starting value and label for the selected encoder."""
        method = METHOD_PRESETS[self._method_key()]
        self.quality_label.setText("质量 CQ" if method.hardware else "质量 CRF")
        self.crf.setRange(1 if method.hardware else 0, 51 if method.hardware else 63)
        self.crf.setValue(method.quality(self._codec_name()))
        self._update_quality_buttons()
        self.crf.setToolTip("数值越低通常越清晰、体积越大；CQ 与 CRF 不可直接比较")
        self.speed_preset.setCurrentText(method.speed)

    def _update_quality_buttons(self, *_args: object) -> None:
        self.quality_up.setEnabled(self.crf.value() < self.crf.maximum())
        self.quality_down.setEnabled(self.crf.value() > self.crf.minimum())

    def _restore_quality(self, value: object) -> None:
        """Restore a saved CRF/CQ only when it fits the selected encoder's scale."""
        try:
            if isinstance(value, bool):
                raise ValueError("boolean is not a quality value")
            quality = int(value)
        except (TypeError, ValueError, OverflowError):
            LOG.warning("Invalid stored CRF/CQ; using the selected method default")
            return
        if self.crf.minimum() <= quality <= self.crf.maximum():
            self.crf.setValue(quality)
        else:
            LOG.warning(
                "Stored quality %s is outside the selected encoder range %s–%s; using its default",
                quality, self.crf.minimum(), self.crf.maximum(),
            )

    def _select_fps(self, identifier: int) -> None:
        self.fps.setVisible(identifier == -2)
        if identifier == -2 and self.fps.value() < 1:
            self.fps.setValue(48)

    def _set_fps(self, value: float) -> None:
        """Restore a saved or scene FPS, retaining custom values."""
        identifier = int(value) if value in (0, 24, 30, 60) else -2
        self.fps_choices.button(identifier).setChecked(True)
        if identifier == -2:
            self.fps.setValue(value)
        self._select_fps(identifier)

    def _selected_fps(self) -> float | None:
        identifier = self.fps_choices.checkedId()
        return (self.fps.value() if identifier == -2 else float(identifier)) if identifier else None

    def _select_bitrate(self, identifier: int) -> None:
        self.max_bitrate.setVisible(identifier == -2)

    def _set_bitrate(self, value: str) -> None:
        """Restore predefined bitrate buttons or an exact custom input."""
        normalized = value.strip().upper()
        identifier = {"": 0, "2M": 2, "4M": 4, "6M": 6}.get(normalized, -2)
        self.bitrate_choices.button(identifier).setChecked(True)
        if identifier == -2:
            self.max_bitrate.setText(value)
        self._select_bitrate(identifier)

    def _selected_bitrate(self) -> str | None:
        identifier = self.bitrate_choices.checkedId()
        if identifier == -2:
            return self.max_bitrate.text().strip() or None
        return f"{identifier}M" if identifier else None

    def _apply_profile(self, _index: int = 0) -> None:
        """Load a content scene; hardware quality remains on its CQ scale."""
        profile = VIDEO_PROFILES.get(self.profile.currentData())
        method = METHOD_PRESETS[self._method_key()]
        self.crf.setValue(method.quality(self._codec_name()) if method.hardware else (
            profile["crf"] if profile else method.quality(self._codec_name())
        ))
        self.speed_preset.setCurrentText(profile["preset"] if profile else method.speed)
        self._set_fps(profile["fps"] if profile and profile["fps"] else 0)
        self._set_bitrate(profile["max_bitrate"] if profile else "")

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
            if self.bitrate_choices.checkedId() == -2 and self._selected_bitrate():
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
        return self.output_panel.directory()

    def _apply_output_directory(self) -> None:
        if self._save_settings():
            self.statusBar().showMessage("输出目录已应用；新加入的音频和视频任务将使用此目录")

    def _sync_output_sources(self) -> None:
        """Protect source files from both queues in the shared output browser."""
        self.output_panel.set_sources(self.task_ids | self.audio_panel.task_ids)

    def _sync_output_busy(self) -> None:
        """Block output deletion while either queue owns a running process."""
        self.output_panel.set_busy(bool(self.active) or bool(self.audio_panel.active))

    def _read_conversion_settings(self) -> ConversionSettings:
        """Validate user input before any task is added to the queue."""
        codec = self._codec_name()
        encoder = METHOD_PRESETS[self._method_key()].encoder(codec)
        preset = self.speed_preset.currentText()
        resolve_encoder_preset(codec, preset, encoder)
        bitrate = self._selected_bitrate()
        if bitrate is not None and parse_bitrate(bitrate) is None:
            self.max_bitrate.setStyleSheet("border: 2px solid #b3261e;")
            raise ValueError("峰值码率格式无效，请输入正数及可选单位，例如 4M 或 6000k")
        return ConversionSettings(
            codec, encoder, self.crf.value(), preset, self._selected_fps(),
            bitrate, self._output_dir(), self.auto_archive.isChecked(),
            False,
        )

    def _add_task(self, name: str, image: bytes, info: VideoInfo) -> None:
        path = Path(name).resolve()
        if path in self.task_ids:
            return
        options = self.import_settings
        assert options is not None
        task = Task(
            uuid4().hex, path, options.codec, options.encoder, options.crf, options.preset,
            options.fps, options.max_bitrate, options.output_dir,
            options.auto_archive, options.preserve_source, media=info,
        )
        self._insert_task(task, image)
        if self.skip_matching_codec and self._can_skip_codec(task):
            self._skip_matching_tasks([task])
        self._refresh_actions()

    def _insert_task(self, task: Task, image: bytes = b"") -> None:
        """Paint an imported or restored video using its captured settings."""
        path, info = task.source, task.media
        self.task_ids.add(path)
        self._sync_output_sources()
        self.tasks.append(task)
        row = self.table.rowCount()
        self.table.insertRow(row)
        self.table.setRowHeight(row, 104)
        number = QTableWidgetItem(str(row + 1))
        number.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
        self.table.setItem(row, 0, number)
        title = QTableWidgetItem(path.name)
        tags = media_badges(info)
        title.setData(Qt.ItemDataRole.UserRole, tags)
        title.setToolTip("\n".join([str(path), *(text for text, _ in tags)]))
        if image:
            pixmap = QPixmap()
            if pixmap.loadFromData(image):
                title.setIcon(QIcon(pixmap))
        self.table.setItem(row, 1, title)
        for column in (2,):
            self.table.setItem(row, column, QTableWidgetItem())
        self.table.setCellWidget(row, 3, QueueOutcomeWidget())
        remove_button = QPushButton("×")
        remove_button.setAccessibleName(f"移除 {path.name}")
        remove_button.setToolTip("移除此视频条目")
        remove_button.setFixedSize(30, 30)
        remove_button.setStyleSheet(
            "QPushButton { color: #a12622; font-size: 20px; font-weight: 600; padding: 0; }"
            "QPushButton:hover { color: #fff; background: #b3261e; }"
        )
        remove_button.clicked.connect(lambda _checked=False, item=task: self._remove_task(item))
        remove_cell = QWidget()
        remove_layout = QHBoxLayout(remove_cell)
        remove_layout.setContentsMargins(2, 2, 2, 2)
        remove_layout.addWidget(remove_button, 0, Qt.AlignmentFlag.AlignCenter)
        self.table.setCellWidget(row, 4, remove_cell)
        self._update_row(task)
        self._refresh_actions()

    def _selected(self) -> list[Task]:
        return [self.tasks[index.row()] for index in self.table.selectionModel().selectedRows()]

    def _remove_task(self, task: Task) -> bool:
        """Remove an idle queue item without detaching an active worker from its task."""
        if task not in self.tasks:
            return False
        if task.identifier in self.active:
            self.statusBar().showMessage("当前运行或归档中的任务不能移除，请先停止并等待任务结束")
            return False
        row = self.tasks.index(task)
        task.ready = False
        self.table.blockSignals(True)
        try:
            self.tasks.pop(row)
            self.table.removeRow(row)
            for following in range(row, self.table.rowCount()):
                self.table.item(following, 0).setText(str(following + 1))
        finally:
            self.table.blockSignals(False)
        self.task_ids.discard(task.source)
        self._sync_output_sources()
        if task.source in (self.compare_panel.source_path, self.compare_panel.output_path):
            self.compare_panel.clear()
            self.compare_panel.status.setText("队列视频已移除，对比播放已关闭。")
        self._refresh_comparison_pairs()
        self._refresh_advice()
        self._refresh_actions()
        self._queue_changed()
        return True

    def _remove_all_tasks(self) -> None:
        active_ids = set(self.active)
        removable = [task for task in self.tasks if task.identifier not in active_ids]
        for task in reversed(removable):
            self._remove_task(task)
        if active_ids:
            self.statusBar().showMessage("已移除其他队列条目；正在运行或归档的任务保留")
        elif removable:
            self.statusBar().showMessage(f"已移除全部 {len(removable)} 个队列条目")
        else:
            self.statusBar().showMessage("队列为空")

    def _refresh_advice(self, *_args: object) -> None:
        """Explain the selected source against controls that affect new tasks."""
        selected = self._selected()
        if len(selected) != 1:
            self.advice_source.setText("选择一条队列视频" if not selected else f"已选 {len(selected)} 条视频")
            self.advice_source.setToolTip("")
            self.advice_recommendation.setText("根据源编码、分辨率、帧率与码率显示针对性建议。")
            self.advice_expectation.setText("请选择单个视频；体积与画质仍需短片试转验证。")
            return
        task = selected[0]
        advice = build_compression_advice(
            task.media, self._codec_name(), self._method_key(), self.crf.value(),
            self._selected_fps(), self._selected_bitrate(), self.speed_preset.currentText(),
        )
        self.advice_source.setText(f"{task.source.name}\n{advice.source}")
        self.advice_source.setToolTip(str(task.source))
        self.advice_recommendation.setText(advice.recommendation)
        self.advice_expectation.setText(
            advice.expectation + "\n当前界面设置仅用于新加入的任务；已入队任务保留原参数。"
        )

    def _update_row(self, task: Task) -> None:
        row = self.tasks.index(task)
        self.table.item(row, 2).setText(task.status)
        self.table.item(row, 2).setToolTip(task.result.get("message", "") if task.result else task.status)
        outcome = self.table.cellWidget(row, 3)
        assert isinstance(outcome, QueueOutcomeWidget)
        if task.result:
            output = task.result.get("archived_to") or task.result.get("output")
            outcome.show_result(output, task.result.get("message", ""))
        else:
            outcome.show_progress(task)
        self._refresh_actions()
        self._queue_changed()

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
        self.archive_one.setEnabled(bool(selected) and all(
            t.status == "已完成" and t.result and t.result.get("output") for t in selected
        ))
        self.skip_matching.setEnabled(True)

    def _set_skip_matching_codec(self, enabled: bool) -> None:
        self.skip_matching_codec = enabled
        self._save_settings()
        if enabled:
            self._skip_matching_tasks(self._selected() or self.tasks)

    def _can_skip_codec(self, task: Task) -> bool:
        return (task.status in {"待开始", "正在排队", "已暂停"} and
                task.identifier not in self.active and
                is_target_codec(task.media.codec, task.codec))

    def _skip_matching_tasks(self, candidates: list[Task]) -> int:
        """Mark only idle same-codec tasks skipped; never interrupt active work."""
        skipped = 0
        for task in list(candidates):
            if self._can_skip_codec(task):
                task.ready = False
                task.status = "已跳过"
                task.result = {
                    "status": "skipped", "input": task.source, "output": None,
                    "message": f"源编码 {task.media.codec} 与目标编码相同，按队列操作跳过",
                }
                self._update_row(task)
                self._remove_task(task)
                skipped += 1
        if skipped:
            self.statusBar().showMessage(f"已跳过 {skipped} 个与目标编码相同的待处理任务")
            self._schedule()
        return skipped

    def _start_selected(self) -> None:
        for task in self._selected():
            self._queue_or_resume(task)
        self._schedule()

    def _start_everything(self) -> None:
        for task in list(self.tasks):
            self._queue_or_resume(task)
        self._schedule()

    def _queue_or_resume(self, task: Task) -> None:
        if task.status not in {"待开始", "已暂停", "暂停中", "失败", "已停止"}:
            return
        if (task.status == "失败" and task.result
                and task.result.get("status") == "archive_error"
                and isinstance(task.result.get("output"), Path)
                and task.result["output"].is_file()):
            task.result["status"] = "success"
            task.ready = True
            task.status = "待归档"
            self._update_row(task)
            return
        if self.skip_matching_codec and self._can_skip_codec(task):
            self._skip_matching_tasks([task])
            return
        worker = self.active.get(task.identifier)
        if worker:
            worker.control.resume()
            task.status = "运行中"
        else:
            task.result = None
            task.progress = checkpoint_progress("video", task.identifier)
            task.elapsed_seconds = 0.0
            task.remaining_seconds = None
            task.encode_speed = 0.0
            task.output_bitrate_bps = 0.0
            task.ready = True
            task.status = "正在排队"
            self._refresh_comparison_pairs()
        self._update_row(task)

    def _pause_selected(self) -> None:
        for task in self._selected():
            self._pause_task(task)

    def _pause_everything(self) -> None:
        for task in self.tasks:
            self._pause_task(task)

    def _pause_task(self, task: Task) -> None:
        worker = self.active.get(task.identifier)
        if worker and task.status == "运行中":
            worker.control.pause()
            task.status = "暂停中"
        elif task.status in {"待开始", "正在排队"}:
            task.ready = False
            task.status = "已暂停"
        self._update_row(task)

    def _stop_selected(self) -> None:
        for task in self._selected():
            worker = self.active.get(task.identifier)
            if worker:
                worker.control.cancel()
                task.status = "正在停止"
            elif task.status not in FINISHED | {"归档中"}:
                task.ready = False
                task.status = "已停止"
            self._update_row(task)

    def _schedule(self) -> None:
        if self._closing:
            return
        while len(self.active) < self.max_parallel_tasks.value():
            task = next((item for item in self.tasks
                         if item.ready and item.status in {"正在排队", "待归档"}), None)
            if task is None:
                break
            archive_only = task.status == "待归档"
            task.ready = False
            task.status = "归档中" if archive_only else "运行中"
            self._update_row(task)
            self._launch(TaskThread(task, archive_only=archive_only))
        self._refresh_actions()

    def _launch(self, worker: TaskThread) -> None:
        if worker.task.source in (self.compare_panel.source_path, self.compare_panel.output_path):
            self.compare_panel.clear()
            self.compare_panel.status.setText("此视频已开始新任务，对比播放已关闭。")
        self.active[worker.task.identifier] = worker
        self._sync_output_busy()
        worker.progress_changed.connect(self._progress)
        worker.state_changed.connect(self._state)
        worker.result_ready.connect(self._result)
        worker.finished.connect(self._worker_ended)
        worker.start()

    def _progress(self, identifier: str, percent: int, elapsed: float,
                  speed: float, remaining: float, output_bitrate: float) -> None:
        task = next((item for item in self.tasks if item.identifier == identifier), None)
        if task:
            if percent >= 0:
                task.progress = max(0, min(percent, 100))
            task.elapsed_seconds = elapsed
            task.encode_speed = speed
            task.remaining_seconds = remaining if remaining >= 0 else None
            task.output_bitrate_bps = output_bitrate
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
        self._refresh_comparison_pairs()
        self.output_panel.schedule_refresh()

    def _worker_ended(self) -> None:
        worker = self.sender()
        if not isinstance(worker, TaskThread):
            return
        if self.active.get(worker.task.identifier) is worker:
            del self.active[worker.task.identifier]
        worker.deleteLater()
        if worker.task.status in {"已归档", "已跳过"}:
            self._remove_task(worker.task)
        self._sync_output_busy()
        self._refresh_actions()
        QTimer.singleShot(0, self._schedule)

    def _parallelism_changed(self, _value: int) -> None:
        self._save_settings()
        self._schedule()

    def _archive_selected(self) -> None:
        selected = self._selected()
        if not selected:
            return
        # Archiving uses the same concurrency limit and stays visible in queue order.
        for task in selected:
            if task.status == "已完成":
                task.ready = True
                task.status = "待归档"
                self._update_row(task)
        self._schedule()

    def _export_log(self) -> None:
        try:
            path = export_log(self.log_path)
        except OSError as error:
            self.statusBar().showMessage(f"导出日志失败：{error}")
            return
        self.statusBar().showMessage(f"日志已导出：{path}")

    def _save_settings(self) -> bool:
        try:
            save_settings({
                "output_dir": self.output_path.text().strip(),
                "codec": self._codec_name(),
                "method": self._method_key(),
                "profile": self.profile.currentData(),
                "crf": self.crf.value(),
                "preset": self.speed_preset.currentText(),
                "fps": self._selected_fps() or 0,
                "max_bitrate": self._selected_bitrate() or "",
                "auto_archive": self.auto_archive.isChecked(),
                "archive_behavior": "replace_smaller",
                "skip_matching_codec": self.skip_matching_codec,
                "video_max_parallel_tasks": self.max_parallel_tasks.value(),
                **self.audio_panel.settings(),
            })
            return True
        except OSError as error:
            LOG.exception("Cannot save settings")
            self.statusBar().showMessage(f"设置保存失败：{error}")
            return False

    def resizeEvent(self, event: QResizeEvent) -> None:
        """Place advice under the controls when the work area is narrow."""
        super().resizeEvent(event)
        if hasattr(self, "tuning_advice_layout"):
            direction = (QBoxLayout.Direction.LeftToRight if self.width() >= 1050
                         else QBoxLayout.Direction.TopToBottom)
            if self.tuning_advice_layout.direction() != direction:
                self.tuning_advice_layout.setDirection(direction)

    def closeEvent(self, event: QCloseEvent) -> None:
        self._closing = True
        if self.active or self.audio_panel.active:
            workers = list(self.active.values())
            for worker in workers:
                worker.control.cancel()
            deadline = time.monotonic() + 15
            for worker in workers:
                timeout_ms = max(0, int((deadline - time.monotonic()) * 1000))
                if not worker.wait(timeout_ms):
                    self._closing = False
                    event.ignore()
                    self.statusBar().showMessage("正在等待视频任务结束，请稍后重试退出")
                    return
        if self.importer:
            self.importer.requestInterruption()
            if not self.importer.wait(10000):
                self._closing = False
                event.ignore()
                self.statusBar().showMessage("正在等待视频预览读取结束，请稍后重试退出")
                return
        if not self.output_panel.stop_scan():
            self._closing = False
            event.ignore()
            self.statusBar().showMessage("正在等待输出目录读取结束，请稍后重试退出")
            return
        if not self.audio_panel.shutdown():
            self._closing = False
            event.ignore()
            self.statusBar().showMessage("正在等待音频任务结束，请稍后重试退出")
            return
        QApplication.processEvents()
        self.compare_panel.shutdown()
        self._save_settings()
        self._queue_save_timer.stop()
        if not self._save_queue():
            self._closing = False
            self.audio_panel._closing = False
            event.ignore()
            return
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
