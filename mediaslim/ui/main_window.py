"""Unified MediaSlim desktop window coordinating transcode, extract, and dedupe."""

from __future__ import annotations

import logging
import math
import sys
import time
from dataclasses import asdict
from pathlib import Path
from uuid import uuid4

from PySide6.QtCore import QEventLoop, QPoint, QSignalBlocker, Qt, QTimer, QUrl
from PySide6.QtGui import QCloseEvent, QDesktopServices, QIcon, QPixmap
from PySide6.QtWidgets import (
    QAbstractSpinBox,
    QApplication,
    QFileDialog,
    QLineEdit,
    QMainWindow,
    QMenu,
    QMessageBox,
    QProgressDialog,
    QPushButton,
    QTableWidgetItem,
)

from mediaslim.config.presets import METHOD_PRESETS
from mediaslim.config.settings import load_settings, save_settings
from mediaslim.dedupe.config import DedupeSettings
from mediaslim.dedupe.video_config import VideoDedupeSettings
from mediaslim.image.core import IMAGE_EXTENSIONS
from mediaslim.media.compression_advice import build_compression_advice
from mediaslim.media.info import VideoInfo, media_badges
from mediaslim.queue.state import load_queue, media_fields, save_queue, saved_result
from mediaslim.storage import APP_ID, LogExportThread, Runtime, RuntimePaths, StartupThread
from mediaslim.ui.components import confirm_destructive, remove_row_button
from mediaslim.ui.main_window_pages import (
    COMPARE_AVAILABLE,
    PAGE_AUDIO,
    PAGE_COMPARE,
    PAGE_DEDUPE_SCAN,
    PAGE_EXTRACT,
    PAGE_IMAGE,
    PAGE_OUTPUT,
    PAGE_VIDEO,
    PAGE_VIDEO_DEDUPE,
    MainWindowPages,
)
from mediaslim.ui.queue_outcome import QueueOutcomeWidget
from mediaslim.ui.theme import VALID_PREFERENCES, apply_appearance, repolish
from mediaslim.ui.video_cell import row_height_for_font
from mediaslim.video.core import (
    DEFAULT_PRESET,
    VIDEO_EXTENSIONS,
    VIDEO_PROFILES,
    is_target_codec,
    parse_bitrate,
    resolve_encoder_preset,
    resolve_video_container,
)
from mediaslim.video.resume import (
    checkpoint_directory,
    checkpoint_media_seconds,
    checkpoint_progress,
    discard_checkpoint,
)
from mediaslim.queue.video_tasks import (
    ConversionSettings,
    ImportThread,
    Task,
    TaskThread,
)

LOG = logging.getLogger(__name__)
FINISHED = {"已完成", "已归档", "已跳过", "未归档", "失败", "已停止", "输出已删除"}


class MainWindow(MainWindowPages, QMainWindow):
    """Own unified settings, queues, worker lifetimes, and shared database workspace."""

    def __init__(self, runtime: Runtime) -> None:
        super().__init__()
        self._runtime = runtime
        self.log_path = runtime.log.path
        self.tasks: list[Task] = []
        self.task_ids: set[Path] = set()
        self.active: dict[str, TaskThread] = {}
        self.importer: ImportThread | None = None
        self.import_settings: ConversionSettings | None = None
        self._export_thread: LogExportThread | None = None
        self._last_export: Path | None = None
        self.compare_fullscreen = False
        self.was_maximized = False
        self.skip_matching_codec = False
        self._closing = False
        self._appearance_mode = "system"

        try:
            settings = load_settings(self._runtime.paths.settings)
        except (OSError, ValueError) as error:
            settings = {}
            LOG.warning("Settings unavailable: %s", error)
            self._startup_settings_error = str(error)
        else:
            self._startup_settings_error = ""

        try:
            self._dedupe_settings = DedupeSettings.from_dict(settings.get("dedupe"))
        except (TypeError, ValueError) as error:
            LOG.warning("Invalid dedupe settings; using defaults: %s", error)
            self._dedupe_settings = DedupeSettings.default_for_machine()

        try:
            self._video_dedupe_settings = VideoDedupeSettings.from_dict(settings.get("video_dedupe"))
        except (TypeError, ValueError) as error:
            LOG.warning("Invalid video dedupe settings; using defaults: %s", error)
            self._video_dedupe_settings = VideoDedupeSettings.default_for_machine()
        self._video_dedupe_settings.move_to_recycle_bin = self._dedupe_settings.move_to_recycle_bin

        self.setWindowTitle("MediaSlim · 媒体压缩与智能去重")
        self.resize(1180, 740)
        self.setMinimumSize(860, 560)
        self._build_ui()

        stored_appearance = settings.get("appearance", "system")
        self._set_appearance_mode(
            stored_appearance if stored_appearance in VALID_PREFERENCES else "system",
            save=False,
        )

        self._loading_queue = False
        self._queue_save_timer = QTimer(self)
        self._queue_save_timer.setSingleShot(True)
        self._queue_save_timer.setInterval(750)
        self._queue_save_timer.timeout.connect(self._save_queue)
        self.audio_panel.queue_changed.connect(self._queue_changed)
        self.extract_panel.queue_changed.connect(self._queue_changed)
        self.image_panel.queue_changed.connect(self._queue_changed)

        self.output_path.setText(
            str(
                settings.get("output_dir")
                or settings.get("audio_output_dir")
                or self._runtime.paths.default_output
            )
        )
        self.codec.button(1 if settings.get("codec") == "av1" else 0).setChecked(True)
        saved_container = settings.get("container", "mp4")
        container_id = {"mp4": 0, "mkv": 1, "source": 2}.get(
            saved_container if isinstance(saved_container, str) else "mp4", 0
        )
        self.container.button(container_id).setChecked(True)
        saved_method = str(settings.get("method", "cpu-balanced"))
        self.method_buttons[
            saved_method if saved_method in METHOD_PRESETS else "cpu-balanced"
        ].setChecked(True)
        self._apply_method()
        profile_index = self.profile.findData(settings.get("profile"))
        self.profile.setCurrentIndex(max(profile_index, 0))
        self._restore_quality(settings.get("crf", self.crf.value()))
        preset_index = self.speed_preset.findText(
            str(settings.get("preset", self.speed_preset.currentText()))
        )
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
            saved_parallelism
            if isinstance(saved_parallelism, int) and not isinstance(saved_parallelism, bool)
            else 1
        )
        self.audio_panel.restore_settings(settings)
        self.extract_panel.restore_settings(settings)
        self.image_panel.restore_settings(settings)

        self.auto_archive.toggled.connect(self._save_settings)
        self.max_parallel_tasks.valueChanged.connect(self._parallelism_changed)
        self.audio_panel.settings_changed.connect(self._save_settings)
        self.extract_panel.settings_changed.connect(self._save_settings)
        self.image_panel.settings_changed.connect(self._save_settings)

        self._restore_queue()
        self._refresh_actions()
        self._refresh_advice()

        if self._startup_settings_error:
            self.statusBar().showMessage(f"无法读取设置，已使用默认值：{self._startup_settings_error}")
        elif runtime.migrated:
            self.statusBar().showMessage("已自动导入原有数据：" + " · ".join(runtime.migrated))

    def _queue_changed(self) -> None:
        if not self._loading_queue and not self._queue_save_timer.isActive():
            self._queue_save_timer.start()

    def _save_queue(self) -> bool:
        """Persist all queues atomically before discarding completed checkpoints."""
        try:
            save_queue(
                [asdict(task) for task in self.tasks],
                self.audio_panel.export_queue(),
                self.image_panel.export_queue(),
                self.extract_panel.export_queue(),
                path=self._runtime.paths.queue,
            )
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
            checkpoint_root = self._runtime.paths.checkpoints / kind
            if checkpoint_root.is_dir():
                for directory in checkpoint_root.iterdir():
                    if directory.is_dir() and directory.name not in current_ids:
                        try:
                            discard_checkpoint(kind, directory.name)
                        except (OSError, ValueError) as error:
                            LOG.warning("Cannot remove abandoned checkpoint %s: %s", directory, error)
        return True

    def _restore_queue(self) -> None:
        """Restore saved queues while treating interrupted workers as paused tasks."""
        try:
            video, audio, image, extract = load_queue(
                include_images=True,
                include_extract=True,
                path=self._runtime.paths.queue,
            )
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
                    container = record.get("container", "mp4")
                    encoder = record["encoder"]
                    crf = record["crf"]
                    preset = record["preset"]
                    fps = record.get("fps")
                    max_bitrate = record.get("max_bitrate")
                    if (
                        not isinstance(codec, str)
                        or not isinstance(container, str)
                        or f".{container}" not in VIDEO_EXTENSIONS
                        or not isinstance(encoder, str)
                        or not isinstance(crf, int)
                        or isinstance(crf, bool)
                        or not isinstance(preset, str)
                        or (fps is not None and (not isinstance(fps, (int, float)) or not math.isfinite(fps)))
                        or (max_bitrate is not None and (not isinstance(max_bitrate, str) or parse_bitrate(max_bitrate) is None))
                    ):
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
                    if (
                        record.get("status") in {"归档中", "待归档"}
                        and restored_result
                        and restored_result.get("output")
                        and restored_result["output"].is_file()
                    ):
                        status = "已完成"
                    saved_progress = checkpoint_progress("video", identifier)
                    if status in {"失败", "已停止"} and saved_progress:
                        status = "已暂停"
                    task = Task(
                        identifier,
                        source,
                        codec,
                        encoder,
                        crf,
                        preset,
                        fps,
                        max_bitrate,
                        output_dir,
                        record.get("auto_archive") is True,
                        record.get("preserve_source") is True,
                        container=container,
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
            self.extract_panel.restore_queue(extract)
            self.image_panel.restore_queue(image)
        finally:
            self._loading_queue = False
        self._sync_output_sources()
        self._refresh_comparison_pairs()
        if (
            self.tasks
            or self.audio_panel.tasks
            or self.extract_panel.tasks
            or self.image_panel.tasks
        ):
            self.statusBar().showMessage("已恢复转换任务队列；点击开始可重启未完成的任务")
        total_restored = (
            len(self.tasks)
            + len(self.audio_panel.tasks)
            + len(self.extract_panel.tasks)
            + len(self.image_panel.tasks)
        )
        total_saved = len(video) + len(audio) + len(image) + len(extract)
        if total_restored < total_saved:
            self._queue_changed()

    def _output_deleted(self, path: Path) -> None:
        for task in self.tasks:
            if task.result and path in (task.result.get("output"), task.result.get("archived_to")):
                task.result["output"] = None
                task.result["archived_to"] = None
                task.result["message"] = "输出文件已从输出目录删除"
                task.status = "输出已删除"
                self._update_row(task)
        self.audio_panel.output_deleted(path)
        self.extract_panel.output_deleted(path)
        self.image_panel.output_deleted(path)
        self._refresh_comparison_pairs()

    def _release_comparison_file(self, path: Path) -> None:
        if self.compare_panel.output_path == path:
            self.compare_panel.clear()
            self.compare_panel.set_status("对比文件已关闭，请重新选择一组文件。")

    def _refresh_comparison_pairs(self) -> None:
        pairs: dict[Path, Path] = {}
        for task in self.tasks:
            output = None
            if task.result:
                candidates = (task.result.get("output"), task.result.get("archived_to"))
                output = next(
                    (path for path in candidates if isinstance(path, Path) and path.is_file()),
                    None,
                )
            if (
                isinstance(output, Path)
                and output.is_file()
                and task.source.is_file()
                and output != task.source
            ):
                pairs[output] = task.source
        for task in self.audio_panel.tasks:
            if (
                task.output is not None
                and task.status == "已完成"
                and task.output.is_file()
                and task.source.is_file()
                and task.output != task.source
            ):
                pairs[task.output] = task.source
        for task in self.image_panel.tasks:
            if (
                task.output is not None
                and task.status == "已完成"
                and task.output.is_file()
                and task.source.is_file()
                and task.output != task.source
            ):
                pairs[task.output] = task.source
        if (
            (self.compare_panel.is_audio or self.compare_panel.is_image)
            and self.compare_panel.output_path is not None
            and pairs.get(self.compare_panel.output_path) != self.compare_panel.source_path
        ):
            self.compare_panel.clear()
            self.compare_panel.set_status("任务已变更，对比已关闭。")
        self.output_panel.set_pairs(
            pairs
            if COMPARE_AVAILABLE
            else {
                output: source
                for output, source in pairs.items()
                if output.suffix.lower() in IMAGE_EXTENSIONS
            }
        )

    def _open_comparison(self, source: Path, output: Path) -> None:
        video_task = next(
            (
                item
                for item in self.tasks
                if item.source == source
                and item.result
                and output in (item.result.get("output"), item.result.get("archived_to"))
            ),
            None,
        )
        audio_task = next(
            (
                item
                for item in self.audio_panel.tasks
                if item.source == source and item.output == output and item.status == "已完成"
            ),
            None,
        )
        image_task = next(
            (
                item
                for item in self.image_panel.tasks
                if item.source == source and item.output == output and item.status == "已完成"
            ),
            None,
        )
        if (
            not (video_task or audio_task or image_task)
            or not source.is_file()
            or not output.is_file()
            or (not COMPARE_AVAILABLE and not image_task)
        ):
            self.statusBar().showMessage("源文件或转换后文件已不存在，请刷新输出页")
            self._refresh_comparison_pairs()
            return
        self.compare_panel.load_pair(source, output, video_task.media.fps if video_task else None)
        self.switch_page(PAGE_COMPARE)

    def _open_video_dedupe_comparison(
        self, source_str: str, output_str: str, fps: float
    ) -> None:
        if not COMPARE_AVAILABLE:
            self.statusBar().showMessage("当前环境缺少 Qt Multimedia，无法使用视频效果对比")
            return
        source = Path(source_str)
        output = Path(output_str)
        if source == output or not source.is_file() or not output.is_file():
            self.statusBar().showMessage("所选对比视频不存在，无法打开效果对比")
            return
        self.compare_panel.load_pair(source, output, fps if fps > 0 else None)
        self.switch_page(PAGE_COMPARE)
        self.statusBar().showMessage(f"已加载对比：{source.name} ↔ {output.name}")

    def _toggle_compare_fullscreen(self) -> None:
        if not self.compare_fullscreen:
            self.was_maximized = self.isMaximized()
            self.compare_fullscreen = True
            self.menuBar().hide()
            self.nav_host.hide()
            self.statusBar().hide()
            self.showFullScreen()
            self.compare_panel.set_fullscreen_state(True)
        else:
            self.compare_fullscreen = False
            if self.was_maximized:
                self.showMaximized()
            else:
                self.showNormal()
            self.menuBar().show()
            self.nav_host.show()
            self.statusBar().show()
            self.compare_panel.set_fullscreen_state(False)

    def _leave_compare_fullscreen(self) -> None:
        if self.compare_fullscreen:
            self._toggle_compare_fullscreen()

    def _codec_name(self) -> str:
        return "av1" if self.codec.checkedId() == 1 else "h265"

    def _selected_container(self) -> str:
        return {0: "mp4", 1: "mkv", 2: "source"}.get(self.container.checkedId(), "mp4")

    def _method_key(self) -> str:
        button = self.method.checkedButton()
        return str(button.property("method")) if button else "cpu-balanced"

    def _apply_method(self, _identifier: int = 0) -> None:
        method = METHOD_PRESETS[self._method_key()]
        self.quality_label.setText("质量 CQ" if method.hardware else "质量 CRF")
        self.crf.setRange(1 if method.hardware else 0, 51 if method.hardware else 63)
        self.crf.setValue(method.quality(self._codec_name()))
        self._update_quality_buttons()
        self.crf.setToolTip("数值越低通常越清晰、体积越大；CQ 与 CRF 不可直接比较")
        self.speed_preset.setCurrentText(method.speed)

    def _update_quality_buttons(self, *_args: object) -> None:
        if hasattr(self, "quality_stepper"):
            self.quality_stepper.sync_state()

    def _restore_quality(self, value: object) -> None:
        try:
            if isinstance(value, bool):
                raise ValueError("boolean is not a quality value")
            quality = int(value)
        except (TypeError, ValueError, OverflowError):
            LOG.warning("Invalid stored CRF/CQ; using the selected method default")
            return
        if self.crf.minimum() <= quality <= self.crf.maximum():
            self.crf.setValue(quality)

    def _select_fps(self, identifier: int) -> None:
        self.fps.setVisible(identifier == -2)
        if identifier == -2 and self.fps.value() < 1:
            self.fps.setValue(48)

    def _set_fps(self, value: float) -> None:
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
        self._validate_video_bitrate()

    def _validate_video_bitrate(self, *_args: object) -> None:
        custom_active = self.bitrate_choices.checkedId() == -2
        raw = self.max_bitrate.text().strip()
        invalid = custom_active and bool(raw) and parse_bitrate(raw) is None
        self.max_bitrate.setProperty("invalid", invalid)
        repolish(self.max_bitrate)
        if invalid:
            self.bitrate_error.setText("格式无效，示例：4M 或 6000k")
            self.bitrate_error.show()
        else:
            self.bitrate_error.hide()

    def _set_bitrate(self, value: str) -> None:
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
        profile = VIDEO_PROFILES.get(self.profile.currentData())
        method = METHOD_PRESETS[self._method_key()]
        self.crf.setValue(
            method.quality(self._codec_name())
            if method.hardware
            else (profile["crf"] if profile else method.quality(self._codec_name()))
        )
        self.speed_preset.setCurrentText(profile["preset"] if profile else method.speed)
        self._set_fps(profile["fps"] if profile and profile["fps"] else 0)
        self._set_bitrate(profile["max_bitrate"] if profile else "")

    def _choose_files(self) -> None:
        paths, _ = QFileDialog.getOpenFileNames(
            self,
            "添加视频",
            "",
            "视频文件 (*.mp4 *.mkv *.avi *.mov *.wmv *.flv *.webm *.m4v *.ts *.mts *.m2ts *.3gp *.mpeg *.mpg)",
        )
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
        self.importer = ImportThread(
            path, self.recursive.isChecked(), self.import_settings.output_dir, files
        )
        self.importer.item_found.connect(self._add_task)
        self.importer.error.connect(self.statusBar().showMessage)
        self.importer.count_found.connect(
            lambda count: self.statusBar().showMessage(f"找到 {count} 个视频，正在读取缩略图")
        )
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
            self.statusBar().showMessage("共用输出目录已应用；新加入的任务将使用此目录")

    def _sync_output_sources(self) -> None:
        self.output_panel.set_sources(
            self.task_ids
            | self.audio_panel.task_ids
            | self.extract_panel.task_ids
            | self.image_panel.task_ids
        )

    def _sync_output_busy(self) -> None:
        self.output_panel.set_busy(
            bool(self.active)
            or bool(self.audio_panel.active)
            or bool(self.extract_panel.active)
            or bool(self.image_panel.active)
        )

    def _read_conversion_settings(self) -> ConversionSettings:
        codec = self._codec_name()
        encoder = METHOD_PRESETS[self._method_key()].encoder(codec)
        preset = self.speed_preset.currentText()
        resolve_encoder_preset(codec, preset, encoder)
        bitrate = self._selected_bitrate()
        if bitrate is not None and parse_bitrate(bitrate) is None:
            self.max_bitrate.setProperty("invalid", True)
            repolish(self.max_bitrate)
            self.bitrate_error.setText("格式无效，示例：4M 或 6000k")
            self.bitrate_error.show()
            raise ValueError("峰值码率格式无效，请输入正数及可选单位，例如 4M 或 6000k")
        return ConversionSettings(
            codec,
            encoder,
            self.crf.value(),
            preset,
            self._selected_fps(),
            bitrate,
            self._output_dir(),
            self.auto_archive.isChecked(),
            False,
            self._selected_container(),
        )

    def _add_task(self, name: str, image: bytes, info: VideoInfo) -> None:
        path = Path(name).resolve()
        if path in self.task_ids:
            return
        options = self.import_settings
        assert options is not None
        task = Task(
            uuid4().hex,
            path,
            options.codec,
            options.encoder,
            options.crf,
            options.preset,
            options.fps,
            options.max_bitrate,
            options.output_dir,
            options.auto_archive,
            options.preserve_source,
            container=resolve_video_container(options.container, path),
            media=info,
        )
        self._insert_task(task, image)
        self._refresh_actions()

    def _insert_task(self, task: Task, image: bytes = b"") -> None:
        path, info = task.source, task.media
        self.task_ids.add(path)
        self._sync_output_sources()
        self.tasks.append(task)
        row = self.table.rowCount()
        self.table.insertRow(row)
        self.table.setRowHeight(row, row_height_for_font(self.table.fontMetrics()))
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
        self.table.setItem(row, 2, QTableWidgetItem())
        self.table.setCellWidget(row, 3, QueueOutcomeWidget())
        self.table.setCellWidget(
            row,
            4,
            remove_row_button(
                f"移除 {path.name}",
                "移除此视频条目",
                lambda item=task: self._remove_task(item),
            ),
        )
        self._update_row(task)
        self._refresh_actions()

    def _handle_video_drop(self, paths: list[Path]) -> None:
        files = [p for p in paths if p.is_file()]
        dirs = [p for p in paths if p.is_dir()]
        if files:
            self._import(files[0], files=files)
        elif dirs:
            self._import(dirs[0])

    def _show_video_context_menu(self, pos: QPoint) -> None:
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
        resumable = {"待开始", "已暂停", "暂停中", "失败", "已停止"}
        if any(t.status in resumable for t in selected):
            start_act = menu.addAction("开始所选")
            start_act.triggered.connect(self._start_selected)
        if any(t.status not in FINISHED | {"归档中"} for t in selected):
            stop_act = menu.addAction("停止所选")
            stop_act.triggered.connect(self._stop_selected)
        remove_act = menu.addAction("移除所选")
        remove_act.setEnabled(all(t.identifier not in self.active for t in selected))
        remove_act.triggered.connect(
            lambda: [self._remove_task(t) for t in reversed(selected)]
        )
        menu.exec(self.table.viewport().mapToGlobal(pos))

    def _selected(self) -> list[Task]:
        return [self.tasks[index.row()] for index in self.table.selectionModel().selectedRows()]

    def _remove_task(self, task: Task) -> bool:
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
            self.compare_panel.set_status("队列视频已移除，对比播放已关闭。")
        self._refresh_comparison_pairs()
        self._refresh_advice()
        self._refresh_actions()
        self._queue_changed()
        return True

    def _remove_all_tasks(self) -> None:
        active_ids = set(self.active)
        removable = [task for task in self.tasks if task.identifier not in active_ids]
        if len(removable) >= 2 and not confirm_destructive(
            self,
            "清空视频队列",
            f"将从视频队列移除 {len(removable)} 个未运行的条目。\n磁盘上的源视频与输出文件不会被删除。",
            "全部移除",
        ):
            return
        for task in reversed(removable):
            self._remove_task(task)
        if active_ids:
            self.statusBar().showMessage("已移除其他队列条目；正在运行或归档的任务保留")
        elif removable:
            self.statusBar().showMessage(f"已移除全部 {len(removable)} 个队列条目")
        else:
            self.statusBar().showMessage("队列为空")

    def _refresh_advice(self, *_args: object) -> None:
        selected = self._selected()
        if len(selected) != 1:
            summary = "选择一条队列视频查看推荐参数与预期" if not selected else f"已选 {len(selected)} 条视频（单选时显示具体建议）"
            self.advice_toggle.setText(f"选中视频建议 · {summary}")
            self.advice_source.setText(
                "选择一条队列视频" if not selected else f"已选 {len(selected)} 条视频"
            )
            self.advice_source.setToolTip("")
            self.advice_recommendation.setText("根据源编码、分辨率、帧率与码率显示针对性建议。")
            self.advice_expectation.setText("请选择单个视频；体积与画质仍需短片试转验证。")
            return
        task = selected[0]
        advice = build_compression_advice(
            task.media,
            self._codec_name(),
            self._method_key(),
            self.crf.value(),
            self._selected_fps(),
            self._selected_bitrate(),
            self.speed_preset.currentText(),
        )
        short_rec = advice.recommendation.splitlines()[0]
        self.advice_toggle.setText(f"选中视频建议 · {task.source.name}：{short_rec}")
        self.advice_source.setText(f"{task.source.name}\n{advice.source}")
        self.advice_source.setToolTip(str(task.source))
        self.advice_recommendation.setText(advice.recommendation)
        self.advice_expectation.setText(
            advice.expectation + "\n当前界面设置仅用于新加入的任务；已入队任务保留原参数。"
        )

    def _update_row(self, task: Task) -> None:
        row = self.tasks.index(task)
        self.table.item(row, 2).setText(task.status)
        self.table.item(row, 2).setToolTip(
            task.result.get("message", "") if task.result else task.status
        )
        outcome = self.table.cellWidget(row, 3)
        assert isinstance(outcome, QueueOutcomeWidget)
        if task.result:
            output = task.result.get("archived_to") or task.result.get("output")
            outcome.show_result(
                output,
                task.result.get("message", ""),
                error=(task.status == "失败"),
            )
        else:
            outcome.show_progress(task)
        remove_cell = self.table.cellWidget(row, 4)
        remove_btn = remove_cell.findChild(QPushButton) if remove_cell is not None else None
        if isinstance(remove_btn, QPushButton):
            remove_btn.setEnabled(task.identifier not in self.active)
        self._refresh_actions()
        self._queue_changed()

    def _refresh_actions(self) -> None:
        if not hasattr(self, "table"):
            return
        selected = self._selected()
        resumable = {"待开始", "已暂停", "暂停中", "失败", "已停止"}
        self.start_one.setEnabled(any(t.status in resumable for t in selected))
        self.pause_one.setEnabled(
            any(t.status in {"待开始", "运行中", "正在排队"} for t in selected)
        )
        self.stop_one.setEnabled(
            any(t.status not in FINISHED | {"归档中"} for t in selected)
        )
        self.start_all.setEnabled(any(t.status in resumable for t in self.tasks))
        self.pause_all.setEnabled(
            any(t.status in {"待开始", "运行中", "正在排队"} for t in self.tasks)
        )
        self.archive_one.setEnabled(
            bool(selected)
            and all(
                t.status == "已完成" and t.result and t.result.get("output")
                for t in selected
            )
        )
        self.skip_matching.setEnabled(True)
        self.remove_all.setEnabled(any(task.identifier not in self.active for task in self.tasks))

    def _set_skip_matching_codec(self, enabled: bool) -> None:
        self.skip_matching_codec = enabled
        self._save_settings()
        if enabled:
            self._schedule()

    def _can_skip_codec(self, task: Task) -> bool:
        return (
            task.status in {"待开始", "正在排队", "已暂停"}
            and task.identifier not in self.active
            and task.container == task.source.suffix.lower().lstrip(".")
            and is_target_codec(task.media.codec, task.codec)
        )

    def _skip_matching_tasks(self, candidates: list[Task], *, reschedule: bool = True) -> int:
        skipped = 0
        for task in list(candidates):
            if self._can_skip_codec(task):
                task.ready = False
                task.status = "已跳过"
                task.result = {
                    "status": "skipped",
                    "input": task.source,
                    "output": None,
                    "message": f"源编码 {task.media.codec} 与目标编码相同，按队列操作跳过",
                }
                self._update_row(task)
                self._remove_task(task)
                skipped += 1
        if skipped:
            self.statusBar().showMessage(f"已跳过 {skipped} 个与目标编码相同的待处理任务")
            if reschedule:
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
        if (
            task.status == "失败"
            and task.result
            and task.result.get("status") == "archive_error"
            and isinstance(task.result.get("output"), Path)
            and task.result["output"].is_file()
        ):
            task.result["status"] = "success"
            task.ready = True
            task.status = "待归档"
            self._update_row(task)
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
            task = next(
                (item for item in self.tasks if item.ready and item.status in {"正在排队", "待归档"}),
                None,
            )
            if task is None:
                break
            archive_only = task.status == "待归档"
            if not archive_only:
                try:
                    options = self._read_conversion_settings()
                    target_container = resolve_video_container(options.container, task.source)
                except (OSError, ValueError) as error:
                    for pending in self.tasks:
                        if pending.ready and pending.status == "正在排队":
                            pending.ready, pending.status = False, "待开始"
                            self._update_row(pending)
                    self.statusBar().showMessage(f"视频参数无效：{error}")
                    break
                if (
                    self.skip_matching_codec
                    and target_container == task.source.suffix.lower().lstrip(".")
                    and is_target_codec(task.media.codec, options.codec)
                ):
                    task.codec, task.container = options.codec, target_container
                    self._skip_matching_tasks([task], reschedule=False)
                    continue
                previous = (
                    task.codec,
                    task.encoder,
                    task.crf,
                    task.preset,
                    task.fps,
                    task.max_bitrate,
                    task.container,
                )
                current = (
                    options.codec,
                    options.encoder,
                    options.crf,
                    options.preset,
                    options.fps,
                    options.max_bitrate,
                    target_container,
                )
                if previous != current:
                    try:
                        had_progress = checkpoint_media_seconds("video", task.identifier) > 0
                        discard_checkpoint("video", task.identifier)
                    except (OSError, ValueError) as error:
                        task.ready, task.status = False, "失败"
                        self.statusBar().showMessage(
                            f"无法重置 {task.source.name} 的旧参数检查点：{error}"
                        )
                        self._update_row(task)
                        continue
                    task.progress = 0
                    if had_progress:
                        self.statusBar().showMessage(f"{task.source.name}：参数已变更，将从头重新转换")
                (
                    task.codec,
                    task.encoder,
                    task.crf,
                    task.preset,
                    task.fps,
                    task.max_bitrate,
                    task.container,
                ) = current
                task.output_dir = options.output_dir
                task.auto_archive = options.auto_archive
            task.ready = False
            task.status = "归档中" if archive_only else "运行中"
            self._update_row(task)
            self._launch(TaskThread(task, archive_only=archive_only))
        self._refresh_actions()

    def _launch(self, worker: TaskThread) -> None:
        if worker.task.source in (self.compare_panel.source_path, self.compare_panel.output_path):
            self.compare_panel.clear()
            self.compare_panel.set_status("此视频已开始新任务，对比播放已关闭。")
        self.active[worker.task.identifier] = worker
        self._sync_output_busy()
        worker.progress_changed.connect(self._progress)
        worker.state_changed.connect(self._state)
        worker.result_ready.connect(self._result)
        worker.finished.connect(self._worker_ended)
        worker.start()

    def _progress(
        self,
        identifier: str,
        percent: int,
        elapsed: float,
        speed: float,
        remaining: float,
        output_bitrate: float,
    ) -> None:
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
            task.status = {
                "paused": "已暂停",
                "running": "运行中",
                "archiving": "归档中",
            }.get(state, task.status)
            self._update_row(task)

    def _result(self, identifier: str, result: object) -> None:
        task = next(item for item in self.tasks if item.identifier == identifier)
        assert isinstance(result, dict)
        task.result = result
        status = result["status"]
        task.status = {
            "success": "已完成",
            "low_saving": "已完成",
            "skipped": "已跳过",
            "cancelled": "已停止",
            "not_smaller": "未归档" if result.get("output") else "已跳过",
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
        for task in selected:
            if task.status == "已完成":
                task.ready = True
                task.status = "待归档"
                self._update_row(task)
        self._schedule()

    def _settings_notice(self, message: str, *, error: bool = False) -> None:
        self._settings_status.setProperty("error", error)
        self._settings_status.setText(message)
        self._settings_status.show()
        repolish(self._settings_status)

    def _open_location(self, path: Path) -> None:
        if not path.exists() or not QDesktopServices.openUrl(QUrl.fromLocalFile(str(path))):
            self._settings_notice(f"无法打开：{path}", error=True)

    def _open_export(self) -> None:
        if self._last_export is not None:
            self._open_location(self._last_export)

    def _export_log(self) -> None:
        if self._export_thread is not None:
            return
        worker = LogExportThread(self._runtime.log)
        self._export_thread = worker
        self._export_btn.setEnabled(False)
        self._settings_notice("正在导出本次运行日志…")
        worker.finished.connect(self._on_export_finished)
        worker.finished.connect(worker.deleteLater)
        worker.start()

    def _on_export_finished(self) -> None:
        worker = self._export_thread
        self._export_thread = None
        self._export_btn.setEnabled(True)
        if worker is not None and worker.result is not None:
            self._last_export = worker.result
            self._open_export_btn.show()
            self._settings_notice(f"已导出日志：{worker.result}")
            self.statusBar().showMessage(f"日志已导出：{worker.result}")
        elif worker is not None:
            self._settings_notice(f"日志导出失败：{worker.error}", error=True)
            self.statusBar().showMessage(f"日志导出失败：{worker.error}")
        if self._closing:
            self.close()

    def _refresh_db_summary(self) -> None:
        if not hasattr(self, "_db_summary_label"):
            return
        try:
            cached = self._runtime.db.image_cache_count()
            groups = self._runtime.db.group_count()
            v_cached = self._runtime.db.video_cache_count()
            v_groups = self._runtime.db.video_group_count()
            self._db_summary_label.setText(
                f"数据库 data.db：图像指纹 {cached:,} 条（待审核 {groups} 组）· "
                f"视频指纹 {v_cached:,} 条（待审核 {v_groups} 组）\n"
                "相关文件：配置 settings.json · 队列 queue.json · 日志目录 logs/"
            )
        except Exception as error:
            self._db_summary_label.setText(f"无法读取数据库统计：{error}")

    def _update_recycle_hint(self) -> None:
        if not hasattr(self, "_recycle_hint"):
            return
        recycle = self._dedupe_settings.move_to_recycle_bin
        self._recycle_hint.setText(
            "当前方式：移入系统回收站（推荐，误删可恢复）。"
            if recycle
            else "当前方式：永久删除（不可恢复，执行前会再次确认）。"
        )

    def _recycle_toggled(self, checked: bool) -> None:
        self._dedupe_settings.move_to_recycle_bin = checked
        self._video_dedupe_settings.move_to_recycle_bin = checked
        self.dedupe.set_move_to_recycle_bin(checked)
        self.video_dedupe_panel.set_move_to_recycle_bin(checked)
        self._update_recycle_hint()
        self._save_settings()

    def _open_dedupe_settings(self) -> None:
        if self.dedupe.open_settings_dialog():
            self._dedupe_settings = self.dedupe.settings
            self._save_settings()
            self._settings_notice("图像去重高级对比参数已保存。")

    def _dedupe_settings_changed(self) -> None:
        self._dedupe_settings = self.dedupe.settings
        self._save_settings()

    def _open_video_dedupe_settings(self) -> None:
        if self.video_dedupe_panel.open_settings_dialog():
            self._video_dedupe_settings = self.video_dedupe_panel.settings
            self._save_settings()
            self._settings_notice("视频去重高级参数已保存。")

    def _video_dedupe_settings_changed(self) -> None:
        self._video_dedupe_settings = self.video_dedupe_panel.settings
        self._save_settings()

    def _set_appearance_mode(self, mode: str, *, save: bool = True) -> None:
        normalized = mode if mode in VALID_PREFERENCES else "system"
        self._appearance_mode = normalized
        if hasattr(self, "appearance_segment"):
            with QSignalBlocker(self.appearance_segment):
                self.appearance_segment.set_value(normalized)
        if hasattr(self, "_appearance_actions") and normalized in self._appearance_actions:
            with QSignalBlocker(self._appearance_actions[normalized]):
                self._appearance_actions[normalized].setChecked(True)
        app = QApplication.instance()
        if isinstance(app, QApplication):
            apply_appearance(app, scheme=normalized)
        if save:
            self._save_settings()

    def _menu_add_files(self) -> None:
        idx = self.pages.currentIndex()
        if idx == PAGE_AUDIO:
            self.audio_panel._choose_files()
        elif idx == PAGE_EXTRACT:
            self.extract_panel._choose_files()
        elif idx == PAGE_IMAGE:
            self.image_panel._choose_files()
        elif idx == PAGE_DEDUPE_SCAN:
            self.dedupe.add_folder()
        elif idx == PAGE_VIDEO_DEDUPE:
            self.video_dedupe_panel.add_folder()
        else:
            self.switch_page(PAGE_VIDEO)
            self._choose_files()

    def _menu_add_folder(self) -> None:
        idx = self.pages.currentIndex()
        if idx == PAGE_AUDIO:
            self.audio_panel._choose_folder()
        elif idx == PAGE_EXTRACT:
            self.extract_panel._choose_folder()
        elif idx == PAGE_IMAGE:
            self.image_panel._choose_folder()
        elif idx == PAGE_DEDUPE_SCAN:
            self.dedupe.add_folder()
        elif idx == PAGE_VIDEO_DEDUPE:
            self.video_dedupe_panel.add_folder()
        else:
            self.switch_page(PAGE_VIDEO)
            self._choose_folder()

    def _menu_open_output_dir(self) -> None:
        try:
            self._open_location(self._output_dir())
        except ValueError as error:
            self.statusBar().showMessage(str(error))

    def _menu_toggle_fullscreen(self) -> None:
        if self.pages.currentIndex() != PAGE_COMPARE:
            self.switch_page(PAGE_COMPARE)
        self._toggle_compare_fullscreen()

    def _menu_start_selected(self) -> None:
        idx = self.pages.currentIndex()
        if idx == PAGE_VIDEO:
            self._start_selected()
        elif idx == PAGE_AUDIO:
            self.audio_panel._start(self.audio_panel._selected())
        elif idx == PAGE_EXTRACT:
            self.extract_panel._start(self.extract_panel._selected())
        elif idx == PAGE_IMAGE:
            self.image_panel._start(self.image_panel._selected())

    def _menu_start_all(self) -> None:
        idx = self.pages.currentIndex()
        if idx == PAGE_VIDEO:
            self._start_everything()
        elif idx == PAGE_AUDIO:
            self.audio_panel._start(self.audio_panel.tasks)
        elif idx == PAGE_EXTRACT:
            self.extract_panel._start(list(self.extract_panel.tasks))
        elif idx == PAGE_IMAGE:
            self.image_panel._start(list(self.image_panel.tasks))

    def _menu_pause_selected(self) -> None:
        idx = self.pages.currentIndex()
        if idx == PAGE_VIDEO:
            self._pause_selected()
        elif idx == PAGE_AUDIO:
            self.audio_panel._pause(self.audio_panel._selected())

    def _menu_stop_selected(self) -> None:
        idx = self.pages.currentIndex()
        if idx == PAGE_VIDEO:
            self._stop_selected()
        elif idx == PAGE_AUDIO:
            self.audio_panel._stop(self.audio_panel._selected())
        elif idx == PAGE_EXTRACT:
            self.extract_panel._stop(self.extract_panel._selected())
        elif idx == PAGE_IMAGE:
            self.image_panel._stop(self.image_panel._selected())

    def _menu_remove_selected(self) -> None:
        focus = QApplication.focusWidget()
        if isinstance(focus, (QLineEdit, QAbstractSpinBox)):
            return
        idx = self.pages.currentIndex()
        if idx == PAGE_VIDEO:
            for task in reversed(self._selected()):
                self._remove_task(task)
        elif idx == PAGE_AUDIO:
            for task in reversed(self.audio_panel._selected()):
                self.audio_panel._remove_task(task)
        elif idx == PAGE_EXTRACT:
            for task in reversed(self.extract_panel._selected()):
                self.extract_panel._remove_task(task.identifier)
        elif idx == PAGE_IMAGE:
            for task in reversed(self.image_panel._selected()):
                self.image_panel._remove(task)
        elif idx == PAGE_DEDUPE_SCAN:
            self.dedupe.remove_folder()
        elif idx == PAGE_VIDEO_DEDUPE:
            self.video_dedupe_panel.remove_folder()
        elif idx == PAGE_OUTPUT:
            row = self.output_panel.table.currentRow()
            if row >= 0:
                title = self.output_panel.table.item(row, 0)
                if title is not None:
                    try:
                        self.output_panel._delete(self.output_panel.directory() / title.text())
                    except ValueError:
                        pass

    def _menu_clear_queue(self) -> None:
        idx = self.pages.currentIndex()
        if idx == PAGE_VIDEO:
            self._remove_all_tasks()
        elif idx == PAGE_AUDIO:
            self.audio_panel._remove_all()
        elif idx == PAGE_EXTRACT:
            self.extract_panel._remove_all()
        elif idx == PAGE_IMAGE:
            self.image_panel._remove_all()

    def _save_settings(self) -> bool:
        try:
            save_settings(
                {
                    "appearance": self._appearance_mode,
                    "output_dir": self.output_path.text().strip(),
                    "codec": self._codec_name(),
                    "container": self._selected_container(),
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
                    **self.extract_panel.settings(),
                    **self.image_panel.settings(),
                    "dedupe": self._dedupe_settings.to_dict(),
                    "video_dedupe": self._video_dedupe_settings.to_dict(),
                },
                path=self._runtime.paths.settings,
            )
            return True
        except OSError as error:
            LOG.exception("Cannot save settings")
            self.statusBar().showMessage(f"设置保存失败：{error}")
            return False

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._sync_sidebar_for_width()

    def closeEvent(self, event: QCloseEvent) -> None:
        self._closing = True
        if self.active or self.audio_panel.active or self.extract_panel.active or self.image_panel.active:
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
            self.statusBar().showMessage("正在等待音频转码任务结束，请稍后重试退出")
            return
        if not self.extract_panel.shutdown():
            self._closing = False
            event.ignore()
            self.statusBar().showMessage("正在等待音频提取任务结束，请稍后重试退出")
            return
        if not self.image_panel.shutdown():
            self._closing = False
            event.ignore()
            self.statusBar().showMessage("正在等待图像任务结束，请稍后重试退出")
            return
        QApplication.processEvents()
        if not self.compare_panel.shutdown():
            self._closing = False
            event.ignore()
            self.statusBar().showMessage("正在等待对比预览结束，请稍后重试退出")
            return
        if not self.dedupe.shutdown():
            self._closing = False
            event.ignore()
            self.statusBar().showMessage("正在等待图像去重任务结束，请稍后重试退出")
            return
        if not self.video_dedupe_panel.shutdown():
            self._closing = False
            event.ignore()
            self.statusBar().showMessage("正在等待视频去重任务结束，请稍后重试退出")
            return
        if self._export_thread is not None:
            event.ignore()
            self.statusBar().showMessage("正在等待日志导出完成后退出")
            return
        self._save_settings()
        self._queue_save_timer.stop()
        if not self._save_queue():
            self._closing = False
            self.audio_panel._closing = False
            self.extract_panel._closing = False
            event.ignore()
            return
        self._runtime.log.logger.info("MediaSlim closed")
        self._runtime.close()
        super().closeEvent(event)


def _show_startup_error(paths: RuntimePaths, error: str) -> None:
    dialog = QMessageBox(
        QMessageBox.Icon.Critical, f"{APP_ID} 无法启动", "无法打开或迁移用户数据。"
    )
    dialog.setTextFormat(Qt.TextFormat.PlainText)
    dialog.setInformativeText(
        f"数据目录：{paths.root}\n"
        "请确认目录可写，且没有其他旧版程序正在占用数据库。"
    )
    dialog.setDetailedText(error)
    open_directory = dialog.addButton("打开数据目录", QMessageBox.ButtonRole.ActionRole)
    dialog.addButton(QMessageBox.StandardButton.Close)
    dialog.exec()
    if dialog.clickedButton() is open_directory:
        path = paths.root if paths.root.is_dir() else paths.root.parent
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(path)))


def main() -> None:
    """Start the unified MediaSlim desktop application."""
    app = QApplication(sys.argv)
    app.setApplicationName(APP_ID)
    apply_appearance(app)
    paths = RuntimePaths.for_current_user()
    app.setQuitOnLastWindowClosed(False)
    startup = StartupThread(paths)
    wait_dialog = QProgressDialog("正在初始化工作区与导入已有数据…", "", 0, 0)
    wait_dialog.setWindowTitle(APP_ID)
    wait_dialog.setCancelButton(None)
    wait_dialog.setWindowFlag(Qt.WindowType.WindowCloseButtonHint, False)
    wait_dialog.setAutoClose(False)
    wait_dialog.setMinimumDuration(250)
    loop = QEventLoop()
    startup.finished.connect(loop.quit)
    startup.start()
    wait_dialog.setValue(0)
    loop.exec()
    wait_dialog.close()
    startup.wait()

    if startup.result is None:
        _show_startup_error(paths, startup.error or "没有收到启动结果。")
        sys.exit(1)

    window = MainWindow(startup.result)
    app.setQuitOnLastWindowClosed(True)
    window.show()
    sys.exit(app.exec())
