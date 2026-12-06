"""Desktop browser and guarded deletion of video and audio output files."""

import logging
import os
from pathlib import Path

from PySide6.QtCore import QThread, QTimer, Signal
from PySide6.QtWidgets import (
    QAbstractItemView, QFileDialog, QHBoxLayout, QHeaderView, QLabel, QLineEdit,
    QMessageBox, QPushButton, QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget,
)

from mediaslim.audio.core import AUDIO_EXTENSIONS
from mediaslim.image.core import IMAGE_EXTENSIONS
from mediaslim.video.core import VIDEO_EXTENSIONS, format_size

OUTPUT_EXTENSIONS = VIDEO_EXTENSIONS | AUDIO_EXTENSIONS | IMAGE_EXTENSIONS


LOG = logging.getLogger(__name__)


class OutputScanThread(QThread):
    """List immediate media files without blocking Qt on slow disks."""

    items_ready = Signal(object)
    error = Signal(str)

    def __init__(self, path: Path) -> None:
        super().__init__()
        self.path = path

    def run(self) -> None:
        items: list[tuple[Path, int]] = []
        try:
            if self.path.exists():
                with os.scandir(self.path) as entries:
                    for entry in entries:
                        if self.isInterruptionRequested():
                            return
                        if (not entry.is_symlink() and entry.is_file()
                                and Path(entry.name).suffix.lower() in OUTPUT_EXTENSIONS):
                            items.append((Path(entry.path), entry.stat().st_size))
            items.sort(key=lambda item: item[0].name.casefold())
            self.items_ready.emit(items)
        except OSError as error:
            LOG.warning("Cannot scan output directory %s: %s", self.path, error)
            self.error.emit(f"无法读取输出目录：{error}")


class OutputPanel(QWidget):
    """Own output browsing and deletion; notify the queue when a file is removed."""

    status_message = Signal(str)
    file_deleting = Signal(object)
    file_deleted = Signal(object)
    compare_requested = Signal(object, object)
    directory_changed = Signal()

    def __init__(self) -> None:
        super().__init__()
        self.scanner: OutputScanThread | None = None
        self.scan_dirty = False
        self.busy = False
        self.source_paths: set[Path] = set()
        self.pairs: dict[Path, Path] = {}
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 12, 16, 12)
        layout.setSpacing(10)
        title = QLabel("输出管理")
        title.setObjectName("pageTitle")
        layout.addWidget(title)
        path_row = QHBoxLayout()
        path_row.addWidget(QLabel("输出目录"))
        self.output_path = QLineEdit()
        self.output_path.setPlaceholderText("选择视频、音频和图像共用的输出目录")
        browse = QPushButton("浏览…")
        browse.clicked.connect(self._choose_output)
        apply = QPushButton("应用")
        apply.setToolTip("保存共用输出目录；仅新加入的任务使用")
        apply.clicked.connect(self._apply_directory)
        refresh = QPushButton("↻ 刷新")
        refresh.clicked.connect(self.refresh)
        path_row.addWidget(self.output_path, 1)
        path_row.addWidget(browse)
        path_row.addWidget(apply)
        path_row.addWidget(refresh)
        layout.addLayout(path_row)
        self.hint = QLabel("当前目录的视频、音频和图像文件")
        layout.addWidget(self.hint)
        self.table = QTableWidget(0, 4)
        self.table.setHorizontalHeaderLabels(["文件", "大小", "对比", "操作"])
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.verticalHeader().setVisible(False)
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.table.setColumnWidth(1, 110)
        self.table.setColumnWidth(2, 86)
        self.table.setColumnWidth(3, 86)
        layout.addWidget(self.table, 1)
        self.refresh_timer = QTimer(self)
        self.refresh_timer.setSingleShot(True)
        self.refresh_timer.timeout.connect(self.refresh)
        self.output_path.textChanged.connect(self.schedule_refresh)
        self.output_path.editingFinished.connect(self._apply_directory)

    def directory(self) -> Path:
        """Return the selected directory, or reject an empty input."""
        raw = self.output_path.text().strip()
        if not raw:
            raise ValueError("请先在输出页指定输出目录")
        return Path(raw).expanduser().resolve()

    def _choose_output(self) -> None:
        folder = QFileDialog.getExistingDirectory(self, "选择输出目录", self.output_path.text())
        if folder:
            self.output_path.setText(folder)
            self._apply_directory()

    def _apply_directory(self) -> None:
        """Accept a selected directory for subsequent video and audio imports."""
        try:
            self.directory()
        except (ValueError, OSError) as error:
            self.status_message.emit(str(error))
            return
        self.directory_changed.emit()

    def schedule_refresh(self) -> None:
        self.refresh_timer.start(350)

    def refresh(self) -> None:
        """Scan the selected folder and ignore results from an older selection."""
        self.refresh_timer.stop()
        try:
            folder = self.directory()
        except ValueError as error:
            self.table.setRowCount(0)
            self.hint.setText(str(error))
            return
        if self.scanner:
            self.scan_dirty = True
            return
        self.hint.setText(f"正在读取：{folder}")
        worker = OutputScanThread(folder)
        self.scanner = worker
        worker.items_ready.connect(self._items_ready)
        worker.error.connect(lambda message: self._scan_error(worker, message))
        worker.finished.connect(self._scan_finished)
        worker.start()

    def _items_ready(self, items: list[tuple[Path, int]]) -> None:
        try:
            current = self.directory()
        except ValueError:
            self.scan_dirty = True
            return
        if not self.scanner or self.scanner.path != current:
            self.scan_dirty = True
            return
        self.table.setRowCount(len(items))
        for row, (path, size) in enumerate(items):
            title = QTableWidgetItem(path.name)
            title.setToolTip(str(path))
            self.table.setItem(row, 0, title)
            self.table.setItem(row, 1, QTableWidgetItem(format_size(size)))
            source = self.pairs.get(path)
            if (path.suffix.lower() in OUTPUT_EXTENSIONS and source and
                    source.suffix.lower() in OUTPUT_EXTENSIONS and
                    source.is_file() and path.is_file()):
                compare = QPushButton("对比")
                compare.setToolTip(f"同步对比 {source.name} 与 {path.name}")
                compare.setEnabled(not self.busy)
                compare.clicked.connect(
                    lambda _checked=False, original=source, result=path:
                    self.compare_requested.emit(original, result)
                )
                self.table.setCellWidget(row, 2, compare)
            else:
                self.table.removeCellWidget(row, 2)
            delete = QPushButton("删除")
            delete.setObjectName("dangerButton")
            delete.setToolTip(f"永久删除：{path.name}")
            delete.setEnabled(not self.busy and path.resolve() not in self.source_paths)
            delete.clicked.connect(lambda _checked=False, file=path: self._delete(file))
            self.table.setCellWidget(row, 3, delete)
        self.hint.setText(f"当前目录的视频、音频和图像文件：{len(items)} 个（不包含子目录）")

    def _scan_error(self, worker: OutputScanThread, message: str) -> None:
        try:
            if worker.path == self.directory():
                self.table.setRowCount(0)
                self.hint.setText(message)
        except ValueError:
            pass

    def _scan_finished(self) -> None:
        assert self.scanner is not None
        self.scanner.deleteLater()
        self.scanner = None
        if self.scan_dirty:
            self.scan_dirty = False
            self.refresh()

    def set_busy(self, busy: bool) -> None:
        """Prevent deletion while an FFmpeg or archive task is active."""
        self.busy = busy
        self._update_buttons()

    def set_sources(self, paths: set[Path]) -> None:
        """Protect queue source files even if the output folder overlaps them."""
        self.source_paths = paths.copy()
        self._update_buttons()

    def set_pairs(self, pairs: dict[Path, Path]) -> None:
        """Expose only exact completed source/output associations for comparison."""
        self.pairs = pairs.copy()
        self.schedule_refresh()

    def _update_buttons(self) -> None:
        try:
            root = self.directory()
        except ValueError:
            root = None
        for row in range(self.table.rowCount()):
            title = self.table.item(row, 0)
            button = self.table.cellWidget(row, 3)
            if title and isinstance(button, QPushButton):
                path = root / title.text() if root else None
                button.setEnabled(path is not None and not self.busy and
                                  path.resolve() not in self.source_paths)
            compare = self.table.cellWidget(row, 2)
            if isinstance(compare, QPushButton):
                compare.setEnabled(not self.busy)

    def _delete(self, path: Path) -> None:
        """Confirm permanent removal and recheck path identity before unlinking."""
        if self.busy:
            self.status_message.emit("任务运行时不能删除输出文件")
            return
        try:
            root = self.directory()
            if (path.is_symlink() or not path.is_file() or
                    path.resolve(strict=True).parent != root or
                    path.suffix.lower() not in OUTPUT_EXTENSIONS or
                    path.resolve() in self.source_paths):
                self.status_message.emit("文件已变化或属于队列源文件，已取消删除")
                self.schedule_refresh()
                return
            original = path.stat()
        except (OSError, ValueError) as error:
            self.status_message.emit(f"无法检查输出文件：{error}")
            self.schedule_refresh()
            return
        if QMessageBox.question(
            self, "永久删除输出文件", f"确定永久删除此文件？\n{path}",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        ) != QMessageBox.StandardButton.Yes:
            return
        self.file_deleting.emit(path)
        try:
            if (self.busy or path.is_symlink() or not path.is_file() or
                    path.resolve(strict=True).parent != self.directory() or
                    path.suffix.lower() not in OUTPUT_EXTENSIONS or
                    path.resolve() in self.source_paths or
                    (path.stat().st_dev, path.stat().st_ino) != (original.st_dev, original.st_ino)):
                raise ValueError("输出目录或文件状态已变化")
            path.unlink()
        except (OSError, ValueError) as error:
            self.status_message.emit(f"删除失败：{error}")
        else:
            self.file_deleted.emit(path)
            self.status_message.emit(f"已删除：{path.name}")
        self.schedule_refresh()

    def stop_scan(self) -> bool:
        """Stop a pending scan before the parent window closes."""
        if self.scanner:
            self.scanner.requestInterruption()
            return self.scanner.wait(10000)
        return True

