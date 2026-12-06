"""Video-to-audio extraction queue panel (integrating video2sound.py into the GUI)."""

from __future__ import annotations

import logging
import math
import time
from collections.abc import Callable
from dataclasses import asdict
from pathlib import Path
from uuid import uuid4

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QAbstractItemView,
    QButtonGroup,
    QCheckBox,
    QFileDialog,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMessageBox,
    QPushButton,
    QSpinBox,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from mediaslim.audio.extract import (
    EXTRACT_FORMATS,
    ExtractOptions,
    remove_source_videos,
)
from mediaslim.audio.extract_tasks import (
    AudioExtractImportThread,
    AudioExtractTask,
    AudioExtractWorker,
)
from mediaslim.media.info import VideoInfo, format_media_size
from mediaslim.queue.state import media_fields
from mediaslim.ui.parallel_controls import parallelism_controls
from mediaslim.ui.queue_outcome import QueueOutcomeWidget
from mediaslim.ui.theme import text_button, text_label
from mediaslim.ui.video_cell import VideoCellDelegate
from mediaslim.video.core import VIDEO_EXTENSIONS

LOG = logging.getLogger(__name__)
FINAL_STATES = {"已完成", "失败", "已停止", "源视频已删除"}


def _extract_badges(media: VideoInfo, audio_codec: str | None) -> list[tuple[str, str]]:
    """Build compact metadata badges for a source video in the audio-extract queue."""
    badges: list[tuple[str, str]] = []
    if media.size_bytes is not None:
        badges.append((format_media_size(media.size_bytes), "#dcecfb"))
    if audio_codec:
        badges.append((f"音轨 {audio_codec.upper()}", "#e0f2eb"))
    if media.codec:
        badges.append((f"视频 {media.codec.upper()}", "#e9ebf5"))
    if media.duration_seconds and math.isfinite(media.duration_seconds):
        minutes, seconds = divmod(round(media.duration_seconds), 60)
        badges.append((f"{minutes}:{seconds:02d}", "#f1e9fc"))
    return badges


class AudioExtractPanel(QWidget):
    """Extract audio tracks from video files with stream-copy and optional source cleanup."""

    status_message = Signal(str)
    settings_changed = Signal()
    sources_changed = Signal()
    activity_changed = Signal()
    output_changed = Signal()
    queue_changed = Signal()

    def __init__(
        self,
        output_directory: Callable[[], Path],
        recycle_enabled: Callable[[], bool],
    ) -> None:
        super().__init__()
        self.output_directory = output_directory
        self.recycle_enabled = recycle_enabled
        self.tasks: list[AudioExtractTask] = []
        self.task_ids: set[Path] = set()
        self.active: dict[str, AudioExtractWorker] = {}
        self.importer: AudioExtractImportThread | None = None
        self.import_error = ""
        self._closing = False

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 12, 16, 12)
        layout.setSpacing(10)

        header = QVBoxLayout()
        header.setSpacing(2)
        header.addWidget(text_label("音频提取", "pageTitle"))
        header.addWidget(
            text_label(
                "从视频中无损分离音频流（不兼容时自动转码 AAC 192k），或指定目标格式批量导出。",
                "muted",
                wrap=True,
            )
        )
        layout.addLayout(header)

        source_row = QHBoxLayout()
        source_row.setSpacing(8)
        self.add_files = text_button("添加视频", icon_name="add")
        self.add_folder = text_button("添加目录", icon_name="folder")
        self.recursive = QCheckBox("包括子目录")
        self.max_parallel_tasks = QSpinBox()
        self.max_parallel_tasks.setRange(1, 16)
        self.max_parallel_tasks.setValue(4)
        self.max_parallel_tasks.setToolTip("最多同时运行的音频提取任务数；默认 4 个")
        self.max_parallel_tasks.setAccessibleName("音频提取最大并发数")
        for widget in (
            self.add_files,
            self.add_folder,
            self.recursive,
            QLabel("最大并发数"),
            parallelism_controls(self.max_parallel_tasks, "音频提取并发数"),
        ):
            source_row.addWidget(widget)
        source_row.addStretch(1)
        layout.addLayout(source_row)

        options_box = QGroupBox("提取参数 · 待启动任务采用当前设置")
        options_layout = QVBoxLayout(options_box)
        options_layout.setSpacing(8)

        format_row = QHBoxLayout()
        format_row.setSpacing(6)
        format_row.addWidget(QLabel("输出格式"))
        self.format_group = QButtonGroup(self)
        self.format_buttons: dict[str, QPushButton] = {}
        for index, (key, fmt) in enumerate(EXTRACT_FORMATS.items()):
            button = QPushButton(fmt.label)
            button.setCheckable(True)
            button.setToolTip(fmt.description)
            button.setProperty("format_key", key)
            self.format_group.addButton(button, index)
            self.format_buttons[key] = button
            format_row.addWidget(button)
        self.format_buttons["copy"].setChecked(True)
        format_row.addStretch(1)
        options_layout.addLayout(format_row)

        mode_row = QHBoxLayout()
        mode_row.setSpacing(6)
        mode_row.addWidget(QLabel("输出位置"))
        self.output_mode_group = QButtonGroup(self)
        self.mode_buttons: dict[str, QPushButton] = {}
        for index, (key, label, tip) in enumerate((
            ("alongside", "源文件同目录", "将提取的音频保存到每个源视频所在文件夹，与原视频同名"),
            ("output_dir", "共用输出目录", "将提取的音频保存到“输出管理”页指定的共用目录"),
        )):
            button = QPushButton(label)
            button.setCheckable(True)
            button.setToolTip(tip)
            button.setProperty("output_mode", key)
            self.output_mode_group.addButton(button, index)
            self.mode_buttons[key] = button
            mode_row.addWidget(button)
        self.mode_buttons["alongside"].setChecked(True)
        mode_row.addStretch(1)
        options_layout.addLayout(mode_row)
        layout.addWidget(options_box)

        self.table = QTableWidget(0, 5)
        self.table.setHorizontalHeaderLabels(["序号", "源视频 · 音轨信息", "状态", "进度 / 输出位置", "操作"])
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.verticalHeader().setVisible(False)
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Fixed)
        self.table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        self.table.horizontalHeader().setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
        self.table.horizontalHeader().setSectionResizeMode(4, QHeaderView.ResizeMode.Fixed)
        self.table.setColumnWidth(0, 52)
        self.table.setColumnWidth(2, 96)
        self.table.setColumnWidth(4, 48)
        self.table.setItemDelegateForColumn(1, VideoCellDelegate(self.table))
        layout.addWidget(self.table, 1)

        actions = QHBoxLayout()
        actions.setSpacing(8)
        self.start_selected = text_button("开始", "primaryButton")
        self.stop_selected = text_button("停止")
        self.start_all = text_button("全部开始")
        self.stop_all = text_button("全部停止")
        self.delete_sources_btn = text_button("删除已完成源视频…", "dangerButton")
        self.delete_sources_btn.setToolTip("仅针对已成功提取音频的任务删除源视频；执行前会要求再次确认")
        self.remove_all = text_button("移除全部")
        for button in (
            self.start_selected,
            self.stop_selected,
            self.start_all,
            self.stop_all,
            self.delete_sources_btn,
            self.remove_all,
        ):
            actions.addWidget(button)
        actions.addStretch(1)
        layout.addLayout(actions)

        self.add_files.clicked.connect(self._choose_files)
        self.add_folder.clicked.connect(self._choose_folder)
        self.format_group.idClicked.connect(lambda _i: self.settings_changed.emit())
        self.output_mode_group.idClicked.connect(lambda _i: self.settings_changed.emit())
        self.max_parallel_tasks.valueChanged.connect(self._parallelism_changed)
        self.table.itemSelectionChanged.connect(self._refresh_actions)
        self.start_selected.clicked.connect(lambda: self._start(self._selected()))
        self.stop_selected.clicked.connect(lambda: self._stop(self._selected()))
        self.start_all.clicked.connect(lambda: self._start(list(self.tasks)))
        self.stop_all.clicked.connect(lambda: self._stop(list(self.tasks)))
        self.delete_sources_btn.clicked.connect(self._delete_completed_sources)
        self.remove_all.clicked.connect(self._remove_all)
        self._refresh_actions()

    def _selected_format(self) -> str:
        button = self.format_group.checkedButton()
        if button is None:
            return "copy"
        return str(button.property("format_key") or "copy")

    def _selected_output_mode(self) -> str:
        button = self.output_mode_group.checkedButton()
        if button is None:
            return "alongside"
        return str(button.property("output_mode") or "alongside")

    def settings(self) -> dict[str, object]:
        """Return persistent UI settings for audio extraction."""
        return {
            "extract_format": self._selected_format(),
            "extract_output_mode": self._selected_output_mode(),
            "extract_max_parallel_tasks": self.max_parallel_tasks.value(),
        }

    def restore_settings(self, saved: dict[str, object]) -> None:
        """Restore persisted settings safely."""
        fmt = str(saved.get("extract_format") or "copy")
        if fmt in self.format_buttons:
            self.format_buttons[fmt].setChecked(True)
        mode = str(saved.get("extract_output_mode") or "alongside")
        if mode in self.mode_buttons:
            self.mode_buttons[mode].setChecked(True)
        parallel = saved.get("extract_max_parallel_tasks", 4)
        if isinstance(parallel, int) and not isinstance(parallel, bool):
            self.max_parallel_tasks.setValue(max(1, min(16, parallel)))

    def _options(self) -> ExtractOptions:
        mode = self._selected_output_mode()
        out_dir = self.output_directory() if mode == "output_dir" else None
        options = ExtractOptions(
            format_key=self._selected_format(),
            output_mode=mode,
            output_dir=out_dir,
        )
        options.validate()
        return options

    def _choose_files(self) -> None:
        extensions = " ".join(f"*{ext}" for ext in sorted(VIDEO_EXTENSIONS))
        paths, _ = QFileDialog.getOpenFileNames(
            self, "选择视频文件", "", f"视频文件 ({extensions});;所有文件 (*)"
        )
        if paths:
            self._import([Path(p) for p in paths])

    def _choose_folder(self) -> None:
        folder = QFileDialog.getExistingDirectory(self, "选择视频目录")
        if folder:
            self._import([Path(folder)])

    def _import(self, paths: list[Path]) -> None:
        if self.importer:
            self.status_message.emit("正在读取视频音轨信息，请稍候")
            return
        try:
            excluded = self.output_directory()
        except ValueError:
            excluded = None
        self.import_error = ""
        self.importer = AudioExtractImportThread(paths, self.recursive.isChecked(), excluded)
        self.importer.item_found.connect(self._add_task)
        self.importer.error.connect(self._import_error)
        self.importer.finished.connect(self._import_finished)
        self.add_files.setEnabled(False)
        self.add_folder.setEnabled(False)
        self.status_message.emit("正在扫描视频并读取音轨信息…")
        self.importer.start()

    def _import_error(self, message: str) -> None:
        self.import_error = message

    def _import_finished(self) -> None:
        assert self.importer is not None
        self.importer.deleteLater()
        self.importer = None
        self.add_files.setEnabled(True)
        self.add_folder.setEnabled(True)
        self.status_message.emit(
            self.import_error or f"音频提取队列共 {len(self.tasks)} 个任务"
        )
        self._refresh_actions()

    def _add_task(self, source: Path, media: VideoInfo, audio_codec: str | None) -> None:
        if source in self.task_ids:
            return
        try:
            options = self._options()
        except ValueError as error:
            self.import_error = str(error)
            return
        task = AudioExtractTask(
            str(uuid4()),
            source,
            options,
            media,
            audio_codec=audio_codec,
        )
        self._insert_task(task)

    def _insert_task(self, task: AudioExtractTask) -> None:
        self.task_ids.add(task.source)
        self.tasks.append(task)
        row = self.table.rowCount()
        self.table.insertRow(row)
        index_item = QTableWidgetItem(str(row + 1))
        index_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
        name_item = QTableWidgetItem(task.source.name)
        name_item.setToolTip(str(task.source))
        name_item.setData(Qt.ItemDataRole.UserRole, _extract_badges(task.media, task.audio_codec))
        status_item = QTableWidgetItem(task.status)
        status_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
        outcome = QueueOutcomeWidget()
        remove = QPushButton("×")
        remove.setObjectName("dangerButton")
        remove.setFixedSize(30, 30)
        remove.setToolTip("从队列中移除")
        remove.setAccessibleName(f"移除 {task.source.name}")
        remove.clicked.connect(lambda _checked=False, tid=task.identifier: self._remove_task(tid))
        remove_cell = QWidget()
        remove_layout = QHBoxLayout(remove_cell)
        remove_layout.setContentsMargins(2, 2, 2, 2)
        remove_layout.addWidget(remove, 0, Qt.AlignmentFlag.AlignCenter)
        self.table.setItem(row, 0, index_item)
        self.table.setItem(row, 1, name_item)
        self.table.setItem(row, 2, status_item)
        self.table.setCellWidget(row, 3, outcome)
        self.table.setCellWidget(row, 4, remove_cell)
        self.table.setRowHeight(row, 108)
        self._update_row(task)
        self.sources_changed.emit()
        self.queue_changed.emit()

    def _row_for(self, identifier: str) -> int:
        for index, task in enumerate(self.tasks):
            if task.identifier == identifier:
                return index
        return -1

    def _selected(self) -> list[AudioExtractTask]:
        rows = sorted({item.row() for item in self.table.selectedItems()})
        return [self.tasks[row] for row in rows if 0 <= row < len(self.tasks)]

    def _update_row(self, task: AudioExtractTask) -> None:
        row = self._row_for(task.identifier)
        if row < 0:
            return
        self.table.item(row, 0).setText(str(row + 1))
        self.table.item(row, 2).setText(task.status)
        outcome = self.table.cellWidget(row, 3)
        if isinstance(outcome, QueueOutcomeWidget):
            if task.status in {"已完成", "源视频已删除"} and task.output is not None:
                outcome.show_result(
                    task.output,
                    f"{'无损直出' if task.mode_used == 'copy' else '转码输出'} · {task.message}",
                )
            elif task.status in {"失败", "已停止"}:
                outcome.show_result(None, task.message or task.status, error=(task.status == "失败"))
            else:
                outcome.show_progress(task)
        remove_cell = self.table.cellWidget(row, 4)
        remove_btn = remove_cell.findChild(QPushButton) if remove_cell is not None else None
        if isinstance(remove_btn, QPushButton):
            remove_btn.setEnabled(task.identifier not in self.active)

    def _refresh_actions(self) -> None:
        selected = self._selected()
        can_start = any(t.identifier not in self.active and t.status in {"待开始", "失败", "已停止"} for t in selected)
        can_stop = any(t.identifier in self.active for t in selected)
        can_start_all = any(t.identifier not in self.active and t.status in {"待开始", "失败", "已停止"} for t in self.tasks)
        can_stop_all = bool(self.active)
        can_delete_src = not self.active and any(
            t.status == "已完成" and not t.source_deleted and t.source.exists()
            for t in self.tasks
        )
        self.start_selected.setEnabled(can_start)
        self.stop_selected.setEnabled(can_stop)
        self.start_all.setEnabled(can_start_all)
        self.stop_all.setEnabled(can_stop_all)
        self.delete_sources_btn.setEnabled(can_delete_src)
        self.remove_all.setEnabled(bool(self.tasks) and not self.active)

    def _parallelism_changed(self, _value: int) -> None:
        self.settings_changed.emit()
        self._schedule()

    def _remove_task(self, identifier: str) -> None:
        row = self._row_for(identifier)
        if row < 0 or identifier in self.active:
            return
        task = self.tasks.pop(row)
        self.task_ids.discard(task.source)
        self.table.removeRow(row)
        for idx, item in enumerate(self.tasks):
            self.table.item(idx, 0).setText(str(idx + 1))
        self.sources_changed.emit()
        self.queue_changed.emit()
        self._refresh_actions()

    def _remove_all(self) -> None:
        if self.active:
            return
        self.tasks.clear()
        self.task_ids.clear()
        self.table.setRowCount(0)
        self.sources_changed.emit()
        self.queue_changed.emit()
        self._refresh_actions()

    def _start(self, tasks: list[AudioExtractTask]) -> None:
        try:
            current_options = self._options()
        except ValueError as error:
            self.status_message.emit(str(error))
            return
        changed = False
        for task in tasks:
            if task.identifier in self.active:
                continue
            if task.status in {"待开始", "失败", "已停止"}:
                task.options = current_options
                task.status = "排队中"
                task.progress = 0
                task.elapsed_seconds = 0.0
                task.remaining_seconds = None
                task.message = ""
                self._update_row(task)
                changed = True
        if changed:
            self.queue_changed.emit()
        self._schedule()
        self._refresh_actions()

    def _stop(self, tasks: list[AudioExtractTask]) -> None:
        changed = False
        for task in tasks:
            if task.identifier in self.active:
                self.active[task.identifier].control.cancel()
            elif task.status == "排队中":
                task.status = "已停止"
                task.message = "已取消排队"
                self._update_row(task)
                changed = True
        if changed:
            self.queue_changed.emit()
        self._refresh_actions()

    def _schedule(self) -> None:
        if self._closing:
            return
        limit = self.max_parallel_tasks.value()
        for task in self.tasks:
            if len(self.active) >= limit:
                break
            if task.status != "排队中" or task.identifier in self.active:
                continue
            task.status = "提取中"
            self._update_row(task)
            worker = AudioExtractWorker(task)
            self.active[task.identifier] = worker
            worker.progress_changed.connect(self._progress)
            worker.state_changed.connect(self._state)
            worker.result_ready.connect(self._result)
            worker.finished.connect(lambda tid=task.identifier: self._worker_finished(tid))
            worker.start()
        self.activity_changed.emit()
        self._refresh_actions()

    def _progress(
        self,
        identifier: str,
        value: int,
        elapsed: float,
        speed: float,
        remaining: float,
        bitrate: float,
    ) -> None:
        row = self._row_for(identifier)
        if row < 0:
            return
        task = self.tasks[row]
        task.progress = value
        task.elapsed_seconds = elapsed
        task.encode_speed = speed
        task.remaining_seconds = None if remaining < 0 else remaining
        task.output_bitrate_bps = bitrate
        self._update_row(task)

    def _state(self, identifier: str, state: str) -> None:
        row = self._row_for(identifier)
        if row < 0:
            return
        self.tasks[row].status = state
        self._update_row(self.tasks[row])

    def _result(
        self,
        identifier: str,
        status: str,
        output: object,
        mode_used: str,
        message: str,
    ) -> None:
        row = self._row_for(identifier)
        if row < 0:
            return
        task = self.tasks[row]
        task.status = status
        task.output = output if isinstance(output, Path) else None
        task.mode_used = mode_used or None
        task.message = message
        self._update_row(task)
        self.output_changed.emit()
        self.queue_changed.emit()
        if status == "已完成" and task.output is not None:
            self.status_message.emit(f"已提取音频：{task.output.name}")
        elif status == "失败":
            self.status_message.emit(f"提取失败：{task.source.name}（{message}）")

    def _worker_finished(self, identifier: str) -> None:
        worker = self.active.pop(identifier, None)
        if worker is not None:
            worker.deleteLater()
        self.activity_changed.emit()
        self._schedule()
        self._refresh_actions()

    def _delete_completed_sources(self) -> None:
        targets = [
            t for t in self.tasks
            if t.status == "已完成" and not t.source_deleted and t.output is not None and t.output.is_file() and t.source.exists()
        ]
        if not targets:
            self.status_message.emit("没有可清理的已完成源视频")
            return
        recycle = self.recycle_enabled()
        mode_text = "移入系统回收站" if recycle else "永久删除"
        answer = QMessageBox.question(
            self,
            "确认删除源视频",
            f"将对 {len(targets)} 个已成功提取音频的视频执行【{mode_text}】。\n"
            "仅影响已完成提取且输出音频仍存在的源视频。\n\n是否继续？",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        deleted, failed, errors = remove_source_videos(
            [t.source for t in targets], recycle=recycle, logger=LOG
        )
        for task in targets:
            if not task.source.exists():
                task.source_deleted = True
                task.status = "源视频已删除"
                self._update_row(task)
        self.sources_changed.emit()
        self.queue_changed.emit()
        self._refresh_actions()
        if failed:
            self.status_message.emit(f"已清理 {deleted} 个源视频，失败 {failed} 个：{errors[0]}")
        else:
            self.status_message.emit(f"已{mode_text} {deleted} 个源视频")

    def export_queue(self) -> list[dict]:
        """Serialize queue tasks for queue.json persistence."""
        return [
            {
                "identifier": task.identifier,
                "source": str(task.source),
                "options": asdict(task.options),
                "media": asdict(task.media),
                "audio_codec": task.audio_codec,
                "status": "待开始" if task.status in {"排队中", "提取中"} else task.status,
                "output": str(task.output) if task.output else None,
                "mode_used": task.mode_used,
                "message": task.message,
                "source_deleted": task.source_deleted,
            }
            for task in self.tasks
        ]

    def restore_queue(self, records: list[dict]) -> None:
        """Restore persisted audio extraction tasks without touching disk files."""
        for record in records:
            if not isinstance(record, dict) or not isinstance(record.get("source"), str):
                continue
            source = Path(record["source"])
            if source in self.task_ids:
                continue
            raw_opt = record.get("options") if isinstance(record.get("options"), dict) else {}
            out_dir_raw = raw_opt.get("output_dir")
            options = ExtractOptions(
                format_key=str(raw_opt.get("format_key") or "copy"),
                output_mode=str(raw_opt.get("output_mode") or "alongside"),
                output_dir=Path(out_dir_raw) if isinstance(out_dir_raw, str) and out_dir_raw else None,
            )
            media = VideoInfo(**media_fields(record.get("media"), VideoInfo))
            out_raw = record.get("output")
            task = AudioExtractTask(
                identifier=str(record.get("identifier") or uuid4()),
                source=source,
                options=options,
                media=media,
                audio_codec=record.get("audio_codec") if isinstance(record.get("audio_codec"), str) else None,
                status=str(record.get("status") or "待开始"),
                output=Path(out_raw) if isinstance(out_raw, str) and out_raw else None,
                mode_used=record.get("mode_used") if isinstance(record.get("mode_used"), str) else None,
                message=str(record.get("message") or ""),
                source_deleted=bool(record.get("source_deleted", False)),
            )
            self._insert_task(task)
        self._refresh_actions()

    def is_busy(self) -> bool:
        return bool(self.active or self.importer)

    def output_deleted(self, path: Path) -> None:
        changed = False
        for task in self.tasks:
            if task.output == path:
                task.output = None
                task.message = "输出文件已删除"
                self._update_row(task)
                changed = True
        if changed:
            self.queue_changed.emit()

    def shutdown(self) -> bool:
        """Gracefully cancel active workers and wait briefly during window close."""
        self._closing = True
        for worker in list(self.active.values()):
            worker.control.cancel()
        deadline = time.monotonic() + 10
        for worker in list(self.active.values()):
            timeout_ms = max(0, int((deadline - time.monotonic()) * 1000))
            if not worker.wait(timeout_ms):
                self._closing = False
                return False
        if self.importer:
            self.importer.requestInterruption()
            if not self.importer.wait(5000):
                self._closing = False
                return False
        return True
