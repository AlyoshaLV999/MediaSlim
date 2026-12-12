"""Image conversion queue, presets, bounded import and parallel scheduling."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from dataclasses import asdict
from pathlib import Path
from uuid import uuid4

from PySide6.QtCore import QPoint, Qt, QUrl, Signal
from PySide6.QtGui import QDesktopServices, QIcon, QPixmap
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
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

from mediaslim.image.core import (
    IMAGE_EXTENSIONS,
    OUTPUT_FORMATS,
    ImageInfo,
    ImageOptions,
    matches_output_format,
)
from mediaslim.image.presets import IMAGE_PRESETS
from mediaslim.image.tasks import (
    ImageImportThread,
    ImageTask,
    ImageThumbnailThread,
    ImageWorker,
)
from mediaslim.media.info import format_media_size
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
from mediaslim.ui.theme import text_button
from mediaslim.ui.video_cell import VideoCellDelegate, row_height_for_font

LOG = logging.getLogger(__name__)
FINAL = {"已完成", "已归档", "已跳过", "失败", "已停止", "输出已删除"}


class ImagePanel(QWidget):
    """Hold image task snapshots and own all image worker lifetimes."""

    status_message = Signal(str)
    settings_changed = Signal()
    sources_changed = Signal()
    activity_changed = Signal()
    output_changed = Signal()
    queue_changed = Signal()

    def __init__(self, output_directory: Callable[[], Path]) -> None:
        super().__init__()
        self.output_directory = output_directory
        self.tasks: list[ImageTask] = []
        self.task_ids: set[Path] = set()
        self.active: dict[str, ImageWorker] = {}
        self.importer: ImageImportThread | None = None
        self.thumbnail_loader: ImageThumbnailThread | None = None
        self._closing = False

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 10, 16, 10)
        layout.setSpacing(6)

        layout.addWidget(
            PageHeader(
                "图像压缩",
                "支持 JPEG XL、PNG、WebP 与 JPEG，提供像素级无损校验与自动替换更小输出。",
                compact=True,
            )
        )

        source = FlowLayout(h_spacing=8, v_spacing=6)
        self.add_files = text_button("添加图像", icon_name="add")
        self.add_folder = text_button("添加目录", icon_name="folder")
        self.recursive = QCheckBox("包括子目录")
        self.recursive.setCursor(Qt.CursorShape.PointingHandCursor)
        self.skip_matching = QCheckBox("跳过同格式")
        self.skip_matching.setCursor(Qt.CursorShape.PointingHandCursor)
        self.skip_matching.setToolTip("跳过与目标扩展名相同的待转换图像；启用时会检查当前队列")
        self.auto_archive = QCheckBox("自动归档")
        self.auto_archive.setCursor(Qt.CursorShape.PointingHandCursor)
        self.auto_archive.setToolTip("转换结果更小才替换源图像；否则保留源文件并删除结果")
        self.max_parallel_tasks = QSpinBox()
        self.max_parallel_tasks.setRange(1, 16)
        self.max_parallel_tasks.setValue(1)
        self.max_parallel_tasks.setToolTip("最多同时运行的图像转换任务；默认 1 个")
        self.max_parallel_tasks.setAccessibleName("图像队列最大并发数")

        concurrency_box = QWidget()
        concurrency_layout = QHBoxLayout(concurrency_box)
        concurrency_layout.setContentsMargins(0, 0, 0, 0)
        concurrency_layout.setSpacing(6)
        concurrency_lbl = QLabel("并发数")
        concurrency_lbl.setToolTip("最多同时运行的图像转换任务；默认 1 个")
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
            source.addWidget(widget)
        layout.addLayout(source)

        group = SurfaceCard(
            "图像输出参数 · 待启动任务采用当前设置",
            margins=(12, 8, 12, 8),
            spacing=6,
        )
        options_layout = group.body_layout

        first = FlowLayout(h_spacing=8, v_spacing=6)
        preset_box = QWidget()
        preset_layout = QHBoxLayout(preset_box)
        preset_layout.setContentsMargins(0, 0, 0, 0)
        preset_layout.setSpacing(6)
        preset_label = QLabel("压缩预设")
        preset_layout.addWidget(preset_label)
        self.preset = QComboBox()
        for key, preset in IMAGE_PRESETS.items():
            self.preset.addItem(preset.label, key)
            self.preset.setItemData(
                self.preset.count() - 1, preset.description, Qt.ItemDataRole.ToolTipRole
            )
        preset_layout.addWidget(self.preset)
        first.addWidget(preset_box)

        fmt_box = QWidget()
        fmt_layout = QHBoxLayout(fmt_box)
        fmt_layout.setContentsMargins(0, 0, 0, 0)
        fmt_layout.setSpacing(6)
        fmt_layout.addWidget(QLabel("格式"))
        self.format_segment = SegmentedControl(
            [
                ("jxl", "JPEG XL", "新一代高压缩率图像格式，支持像素无损"),
                ("png", "PNG", "通用无损格式"),
                ("webp", "WebP", "网页与移动端通用高压缩格式"),
                ("jpeg", "JPEG", "传统有损照片格式"),
            ],
            wrap=True,
        )
        fmt_layout.addWidget(self.format_segment)
        first.addWidget(fmt_box)

        self.lossless = QCheckBox("像素无损")
        self.lossless.setCursor(Qt.CursorShape.PointingHandCursor)
        first.addWidget(self.lossless)
        options_layout.addLayout(first)

        second = FlowLayout(h_spacing=12, v_spacing=6)
        self.quality = QSpinBox()
        self.quality.setRange(1, 100)
        self.quality.setAccessibleName("图像质量 1 至 100")
        self.quality.setToolTip("有损格式：越高通常越清晰也越大；无损模式不使用质量值")
        self.effort = QSpinBox()
        self.effort.setRange(1, 9)
        self.effort.setAccessibleName("图像编码强度 1 至 9")
        self.effort.setToolTip("越高通常更慢、可能更省空间；JPEG 不使用此设置")

        self.quality_stepper = parallelism_controls(self.quality, "图像质量")
        self.effort_stepper = parallelism_controls(self.effort, "编码强度")

        quality_box = QWidget()
        quality_layout = QHBoxLayout(quality_box)
        quality_layout.setContentsMargins(0, 0, 0, 0)
        quality_layout.setSpacing(6)
        quality_label = QLabel("质量")
        quality_layout.addWidget(quality_label)
        quality_layout.addWidget(self.quality_stepper)

        aligned_label_width = max(
            preset_label.sizeHint().width(), quality_label.sizeHint().width()
        )
        preset_label.setMinimumWidth(aligned_label_width)
        quality_label.setMinimumWidth(aligned_label_width)

        effort_box = QWidget()
        effort_layout = QHBoxLayout(effort_box)
        effort_layout.setContentsMargins(0, 0, 0, 0)
        effort_layout.setSpacing(6)
        effort_layout.addWidget(QLabel("编码强度"))
        effort_layout.addWidget(self.effort_stepper)

        second.addWidget(quality_box)
        second.addWidget(effort_box)
        options_layout.addLayout(second)
        layout.addWidget(group)

        self.table = QTableWidget(0, 5)
        self.table.setHorizontalHeaderLabels(["序号", "图像 · 源信息", "状态", "进度 / 结果位置", "操作"])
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
        self.table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self._show_context_menu)

        empty_add = text_button("添加图像", "primaryButton", "add")
        empty_add.clicked.connect(self._choose_files)
        empty_folder = text_button("添加目录", icon_name="folder")
        empty_folder.clicked.connect(self._choose_folder)
        empty_state = EmptyState(
            "image",
            "图像队列为空",
            "添加图像或目录开始压缩，也可以直接将图像文件拖放到此处。",
            [empty_add, empty_folder],
        )
        attach_table_empty_state(self.table, empty_state)
        self.table.setMinimumHeight(max(180, empty_state.minimumSizeHint().height() + 42))
        layout.addWidget(self.table, 1)

        actions = FlowLayout(h_spacing=8, v_spacing=6)
        self.start_selected = text_button("开始", "primaryButton", "play")
        self.stop_selected = text_button("停止", icon_name="stop")
        self.start_all = text_button("全部开始", icon_name="play")
        self.stop_all = text_button("全部停止", icon_name="stop")
        self.remove_all = text_button("移除全部")
        for button in (
            self.start_selected,
            self.stop_selected,
            self.start_all,
            self.stop_all,
            self.remove_all,
        ):
            actions.addWidget(button)
        layout.addLayout(actions)

        self.add_files.clicked.connect(self._choose_files)
        self.add_folder.clicked.connect(self._choose_folder)
        self.preset.currentIndexChanged.connect(self._apply_preset)
        self.format_segment.valueChanged.connect(self._format_changed)
        self.format_segment.valueChanged.connect(lambda _v: self.settings_changed.emit())
        for control in (self.quality, self.effort, self.max_parallel_tasks):
            control.valueChanged.connect(lambda _value: self.settings_changed.emit())
        self.max_parallel_tasks.valueChanged.connect(lambda _value: self._schedule())
        self.lossless.toggled.connect(lambda _checked: self.settings_changed.emit())
        self.lossless.toggled.connect(self._format_changed)
        self.auto_archive.toggled.connect(lambda _checked: self.settings_changed.emit())
        self.skip_matching.toggled.connect(self._skip_changed)
        self.table.itemSelectionChanged.connect(self._refresh_actions)
        self.start_selected.clicked.connect(lambda: self._start(self._selected()))
        self.stop_selected.clicked.connect(lambda: self._stop(self._selected()))
        self.start_all.clicked.connect(lambda: self._start(list(self.tasks)))
        self.stop_all.clicked.connect(lambda: self._stop(list(self.tasks)))
        self.remove_all.clicked.connect(self._remove_all)

        enable_file_drop(
            self,
            self._import,
            accept_files=True,
            accept_dirs=True,
            extensions=IMAGE_EXTENSIONS,
            extra_targets=[self.table.viewport()],
        )

        self._apply_preset()
        self._refresh_actions()

    def _format_key(self) -> str:
        return str(self.format_segment.current_value() or "jxl")

    def _apply_preset(self, *_args: object) -> None:
        preset = IMAGE_PRESETS[self.preset.currentData()]
        self.format_segment.set_value(preset.format_key)
        self.quality.setValue(preset.quality)
        self.effort.setValue(preset.effort)
        self.lossless.setChecked(preset.lossless)
        self._format_changed()
        self.settings_changed.emit()

    def _format_changed(self, *_args: object) -> None:
        key = self._format_key()
        if key == "png":
            self.lossless.setChecked(True)
        elif key == "jpeg":
            self.lossless.setChecked(False)
        self.lossless.setEnabled(key not in {"png", "jpeg"})
        self.quality.setEnabled(key != "png" and not self.lossless.isChecked())
        self.effort.setEnabled(key != "jpeg")

    def settings(self) -> dict[str, object]:
        """Return preferences; idle tasks adopt current values when a worker starts."""
        return {
            "image_preset": self.preset.currentData(),
            "image_format": self._format_key(),
            "image_quality": self.quality.value(),
            "image_effort": self.effort.value(),
            "image_lossless": self.lossless.isChecked(),
            "image_auto_archive": self.auto_archive.isChecked(),
            "image_skip_matching": self.skip_matching.isChecked(),
            "image_max_parallel_tasks": self.max_parallel_tasks.value(),
        }

    def restore_settings(self, values: dict[str, object]) -> None:
        key = values.get("image_preset")
        if isinstance(key, str) and key in IMAGE_PRESETS:
            self.preset.setCurrentIndex(self.preset.findData(key))
        fmt = values.get("image_format")
        if isinstance(fmt, str) and fmt in OUTPUT_FORMATS:
            self.format_segment.set_value(fmt)
        for name, control in (
            ("image_quality", self.quality),
            ("image_effort", self.effort),
            ("image_max_parallel_tasks", self.max_parallel_tasks),
        ):
            value = values.get(name)
            if type(value) is int and control.minimum() <= value <= control.maximum():
                control.setValue(value)
        self.lossless.setChecked(values.get("image_lossless", self.lossless.isChecked()) is True)
        self.auto_archive.setChecked(values.get("image_auto_archive") is True)
        self.skip_matching.setChecked(values.get("image_skip_matching") is True)
        self._format_changed()

    def _options(self) -> ImageOptions:
        options = ImageOptions(
            self._format_key(),
            self.quality.value(),
            self.effort.value(),
            self.lossless.isChecked(),
            self.output_directory(),
        )
        options.validate()
        return options

    def _choose_files(self) -> None:
        patterns = " ".join(f"*{suffix}" for suffix in sorted(IMAGE_EXTENSIONS))
        files, _ = QFileDialog.getOpenFileNames(
            self, "添加图像", "", f"图像文件 ({patterns});;所有文件 (*)"
        )
        if files:
            self._import([Path(file) for file in files])

    def _choose_folder(self) -> None:
        folder = QFileDialog.getExistingDirectory(self, "添加图像目录")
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
        worker = ImageImportThread(paths, self.recursive.isChecked(), options.output_dir)
        self.importer = worker
        auto_archive = self.auto_archive.isChecked()
        self.add_files.setEnabled(False)
        self.add_folder.setEnabled(False)
        worker.found.connect(
            lambda path, info, image: self._add(path, info, image, options, auto_archive)
        )
        worker.error.connect(self.status_message.emit)
        worker.finished.connect(lambda: self._import_finished(worker))
        worker.start()
        self.status_message.emit("正在扫描并读取图像信息…")

    def _import_finished(self, worker: ImageImportThread) -> None:
        if self.importer is worker:
            self.importer = None
        worker.deleteLater()
        self.add_files.setEnabled(True)
        self.add_folder.setEnabled(True)
        self.status_message.emit(f"图像队列：{len(self.tasks)} 个文件")

    def _add(
        self,
        path: Path,
        info: ImageInfo,
        thumbnail: object,
        options: ImageOptions,
        auto_archive: bool,
    ) -> None:
        if path in self.task_ids:
            return
        task = ImageTask(uuid4().hex, path, options, info, auto_archive)
        self._insert(task, thumbnail)

    def _insert(self, task: ImageTask, thumbnail: object = None) -> None:
        row = self.table.rowCount()
        self.table.insertRow(row)
        self.table.setRowHeight(row, row_height_for_font(self.table.fontMetrics()))
        self.tasks.append(task)
        self.task_ids.add(task.source)
        number = QTableWidgetItem(str(row + 1))
        number.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
        self.table.setItem(row, 0, number)
        title = QTableWidgetItem(task.source.name)
        info = task.media
        badges = [
            (info.codec.upper(), "#e3f4e7"),
            (f"{info.width}×{info.height}", "#dcecfb"),
            (f"{info.bit_depth} 位", "#f1e9fc"),
            ("透明" if info.alpha else "无透明", "#e2f3f4"),
            (info.pixel_format, "#fff0d5"),
            (format_media_size(info.size_bytes), "#e9ebf5"),
        ]
        title.setData(Qt.ItemDataRole.UserRole, badges)
        title.setToolTip("\n".join([str(task.source), *(badge for badge, _ in badges)]))
        if thumbnail is not None and not thumbnail.isNull():
            title.setData(Qt.ItemDataRole.DecorationRole, QIcon(QPixmap.fromImage(thumbnail)))
        self.table.setItem(row, 1, title)
        self.table.setItem(row, 2, QTableWidgetItem())
        self.table.setCellWidget(row, 3, QueueOutcomeWidget())
        self.table.setCellWidget(
            row,
            4,
            remove_row_button(
                f"从图像队列移除 {task.source.name}",
                "只移除队列条目，不删除文件",
                lambda entry=task: self._remove(entry),
            ),
        )
        self._update(task)
        self.sources_changed.emit()

    def export_queue(self) -> list[dict]:
        return [asdict(task) for task in self.tasks]

    def restore_queue(self, records: list[dict]) -> None:
        """Restore committed task snapshots; interrupted conversions restart from source."""
        restored: list[tuple[str, Path]] = []
        for record in records:
            try:
                identifier = record["identifier"]
                if not isinstance(identifier, str) or len(identifier) > 80:
                    raise ValueError("图像任务标识无效")
                source = Path(record["source"])
                option_data = record["options"]
                media_data = record["media"]
                options = ImageOptions(
                    option_data["format_key"],
                    option_data["quality"],
                    option_data["effort"],
                    option_data["lossless"],
                    Path(option_data["output_dir"]),
                )
                options.validate()
                info = ImageInfo(**media_data)
                if (
                    type(info.width) is not int
                    or info.width <= 0
                    or type(info.height) is not int
                    or info.height <= 0
                    or type(info.bit_depth) is not int
                    or info.bit_depth <= 0
                    or type(info.size_bytes) is not int
                    or info.size_bytes < 0
                    or type(info.alpha) is not bool
                    or not isinstance(info.codec, str)
                    or not isinstance(info.pixel_format, str)
                ):
                    raise ValueError("保存的图像信息无效")
                if source in self.task_ids or record.get("status") in {"已归档", "已跳过"}:
                    continue
                status = record.get("status")
                if status not in FINAL | {"待开始"}:
                    status = "已停止"
                output = record.get("output")
                task = ImageTask(
                    identifier,
                    source,
                    options,
                    info,
                    record.get("auto_archive") is True,
                    status,
                    False,
                    Path(output) if isinstance(output, str) and output else None,
                    str(record.get("message") or ""),
                )
                self._insert(task)
                if source.is_file():
                    restored.append((identifier, source))
            except (KeyError, TypeError, ValueError, OSError) as error:
                LOG.warning("Skipping invalid saved image task: %s", error)
        if restored:
            loader = ImageThumbnailThread(restored)
            self.thumbnail_loader = loader
            loader.ready.connect(self._restore_thumbnail)
            loader.finished.connect(lambda: self._thumbnail_finished(loader))
            loader.start()

    def _restore_thumbnail(self, identifier: str, image: object) -> None:
        task = next((task for task in self.tasks if task.identifier == identifier), None)
        if task and not image.isNull():
            item = self.table.item(self.tasks.index(task), 1)
            item.setData(Qt.ItemDataRole.DecorationRole, QIcon(QPixmap.fromImage(image)))

    def _thumbnail_finished(self, loader: ImageThumbnailThread) -> None:
        if self.thumbnail_loader is loader:
            self.thumbnail_loader = None
        loader.deleteLater()

    def _selected(self) -> list[ImageTask]:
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
        resumable = {"待开始", "已停止", "失败", "输出已删除"}
        if any(t.status in resumable for t in selected):
            start_act = menu.addAction("开始所选")
            start_act.triggered.connect(lambda: self._start(selected))
        if any(t.status not in FINAL for t in selected):
            stop_act = menu.addAction("停止所选")
            stop_act.triggered.connect(lambda: self._stop(selected))
        remove_act = menu.addAction("移除所选")
        remove_act.setEnabled(all(t.identifier not in self.active for t in selected))
        remove_act.triggered.connect(lambda: [self._remove(t) for t in reversed(selected)])
        menu.exec(self.table.viewport().mapToGlobal(pos))

    def _update(self, task: ImageTask) -> None:
        row = self.tasks.index(task)
        item = self.table.item(row, 2)
        item.setText(task.status)
        item.setToolTip(task.message or task.status)
        outcome = self.table.cellWidget(row, 3)
        assert isinstance(outcome, QueueOutcomeWidget)
        if task.status in FINAL:
            outcome.show_result(task.output, task.message, error=(task.status == "失败"))
        else:
            outcome.progress_bar.setRange(0, 0 if task.status in {"运行中", "归档中"} else 100)
            outcome.primary.set_full_text(
                task.message
                or ("待开始 · 启动时采用当前参数" if task.status == "待开始" else task.status)
            )
            outcome.secondary.hide()
            outcome.setCurrentIndex(0)
        remove_cell = self.table.cellWidget(row, 4)
        remove_btn = remove_cell.findChild(QPushButton) if remove_cell is not None else None
        if isinstance(remove_btn, QPushButton):
            remove_btn.setEnabled(task.identifier not in self.active)
        self._refresh_actions()
        self.queue_changed.emit()

    def _refresh_actions(self) -> None:
        selected = self._selected()
        resumable = {"待开始", "已停止", "失败", "输出已删除"}
        self.start_selected.setEnabled(any(task.status in resumable for task in selected))
        self.start_all.setEnabled(any(task.status in resumable for task in self.tasks))
        self.stop_selected.setEnabled(any(task.status not in FINAL for task in selected))
        self.stop_all.setEnabled(any(task.status not in FINAL for task in self.tasks))
        self.remove_all.setEnabled(any(task.identifier not in self.active for task in self.tasks))

    def _skip_changed(self, enabled: bool) -> None:
        self.settings_changed.emit()
        if enabled:
            self._schedule()

    def _remove(self, task: ImageTask) -> bool:
        if task.identifier in self.active:
            self.status_message.emit("运行中的图像任务须先停止，再移除")
            return False
        try:
            row = self.tasks.index(task)
        except ValueError:
            return False
        self.table.removeRow(row)
        self.tasks.pop(row)
        self.task_ids.discard(task.source)
        for index in range(row, self.table.rowCount()):
            self.table.item(index, 0).setText(str(index + 1))
        self.sources_changed.emit()
        self._refresh_actions()
        self.queue_changed.emit()
        return True

    def _remove_all(self) -> None:
        removable = [task for task in self.tasks if task.identifier not in self.active]
        if len(removable) >= 2 and not confirm_destructive(
            self,
            "清空图像队列",
            f"将从图像队列移除 {len(removable)} 个未运行的条目。\n磁盘上的源图像与输出文件不会被删除。",
            "全部移除",
        ):
            return
        count = sum(self._remove(task) for task in reversed(removable))
        self.status_message.emit(f"已移除 {count} 个图像队列条目")

    def _start(self, tasks: list[ImageTask]) -> None:
        try:
            self._options()
        except (OSError, ValueError) as error:
            self.status_message.emit(str(error))
            return
        for task in tasks:
            if task.status not in {"待开始", "已停止", "失败", "输出已删除"}:
                continue
            task.ready, task.status, task.output, task.message = True, "正在排队", None, ""
            self._update(task)
        self._schedule()

    def _stop(self, tasks: list[ImageTask]) -> None:
        for task in tasks:
            worker = self.active.get(task.identifier)
            if worker:
                worker.cancel_requested.set()
                task.status = "正在停止"
            elif task.status not in FINAL:
                task.ready, task.status, task.message = False, "已停止", "任务已停止"
            self._update(task)

    def _schedule(self) -> None:
        if self._closing:
            return
        while len(self.active) < self.max_parallel_tasks.value():
            task = next(
                (task for task in self.tasks if task.ready and task.status == "正在排队"),
                None,
            )
            if task is None:
                break
            try:
                options = self._options()
            except (OSError, ValueError) as error:
                for pending in self.tasks:
                    if pending.ready and pending.status == "正在排队":
                        pending.ready, pending.status, pending.message = False, "待开始", str(error)
                        self._update(pending)
                self.status_message.emit(f"图像参数无效：{error}")
                break
            if self.skip_matching.isChecked() and matches_output_format(
                task.source, options.format_key
            ):
                self._remove(task)
                self.status_message.emit(f"已跳过同格式图像：{task.source.name}")
                continue
            task.options = options
            task.auto_archive = self.auto_archive.isChecked()
            task.ready, task.status = False, "运行中"
            task.message = (
                f"{options.format_key.upper()} · "
                f"{'像素无损' if options.lossless else f'质量 {options.quality}'} · "
                f"强度 {options.effort}"
            )
            worker = ImageWorker(task)
            self.active[task.identifier] = worker
            worker.state_changed.connect(self._state)
            worker.result_ready.connect(self._result)
            worker.finished.connect(lambda owned=worker: self._finished(owned))
            self._update(task)
            self.activity_changed.emit()
            worker.start()

    def _state(self, identifier: str, status: str) -> None:
        task = next((task for task in self.tasks if task.identifier == identifier), None)
        if task and task.status != "正在停止":
            task.status = status
            self._update(task)

    def _result(
        self, identifier: str, status: str, output: Path | None, message: str
    ) -> None:
        task = next((task for task in self.tasks if task.identifier == identifier), None)
        if task:
            task.status, task.output, task.message = status, output, message
            self._update(task)
            self.output_changed.emit()
            self.status_message.emit(f"{task.source.name}：{status} — {message}")

    def _finished(self, worker: ImageWorker) -> None:
        if self.active.get(worker.task.identifier) is worker:
            del self.active[worker.task.identifier]
        worker.deleteLater()
        if worker.task.status in {"已归档", "已跳过"}:
            self._remove(worker.task)
        self.activity_changed.emit()
        self._schedule()

    def output_deleted(self, path: Path) -> None:
        for task in self.tasks:
            if task.output == path:
                task.output, task.status, task.message = None, "输出已删除", "输出文件已删除"
                self._update(task)

    def shutdown(self) -> bool:
        """Cancel active encoders and wait before Qt destroys their owners."""
        self._closing = True
        workers = list(self.active.values())
        for worker in workers:
            worker.cancel_requested.set()
        deadline = time.monotonic() + 15
        for worker in workers:
            if not worker.wait(max(0, int((deadline - time.monotonic()) * 1000))):
                self._closing = False
                return False
        if self.importer:
            self.importer.requestInterruption()
            if not self.importer.wait(12000):
                self._closing = False
                return False
        if self.thumbnail_loader:
            self.thumbnail_loader.requestInterruption()
            if not self.thumbnail_loader.wait(12000):
                self._closing = False
                return False
        return True
