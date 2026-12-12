"""Side-by-side manual review dialog for duplicate image groups."""

from __future__ import annotations

import logging
import sqlite3
from pathlib import Path

from PySide6.QtCore import QSize, Qt, Slot
from PySide6.QtGui import QImageReader, QKeySequence, QPixmap, QShortcut
from PySide6.QtWidgets import (
    QCheckBox,
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QProgressBar,
    QScrollArea,
    QSlider,
    QVBoxLayout,
    QWidget,
)

from mediaslim.db.database import Database
from mediaslim.dedupe.config import DedupeSettings
from mediaslim.dedupe.workers import ReviewDeleteThread
from mediaslim.ui.components import FlowLayout, confirm_destructive
from mediaslim.ui.theme import repolish, text_button, text_label

MAX_PREVIEW_SIDE = 720


def format_bytes(n: int) -> str:
    value = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            return f"{value:.2f} {unit}"
        value /= 1024
    return f"{value:.2f} TB"


class ImageCard(QFrame):
    """Selectable duplicate candidate card with live-scaled preview."""

    def __init__(self, row: sqlite3.Row, thumb_size: int) -> None:
        super().__init__()
        self.row = row
        self.setObjectName("imageCard")
        self.setProperty("selected", False)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 12, 12, 12)
        layout.setSpacing(8)

        self.image = QLabel()
        self.image.setObjectName("imagePreview")
        self.image.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.image.setMinimumSize(260, 220)
        layout.addWidget(self.image, 1)

        name = text_label(Path(row["path"]).name, "fileName", wrap=True)
        layout.addWidget(name)

        info = text_label(
            f"{row['width']} × {row['height']} · {format_bytes(int(row['file_size']))}",
            "muted",
        )
        layout.addWidget(info)

        self.check = QCheckBox("保留这张图像")
        self.check.setAccessibleName(f"保留 {Path(row['path']).name}")
        self.check.toggled.connect(self._sync_selection_style)
        layout.addWidget(self.check)

        path_label = text_label(row["path"], "imagePath", wrap=True)
        path_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        layout.addWidget(path_label)

        reader = QImageReader(row["path"])
        reader.setAutoTransform(True)
        source_size = reader.size()
        bounds = QSize(MAX_PREVIEW_SIDE, MAX_PREVIEW_SIDE)
        if (
            source_size.isValid()
            and max(source_size.width(), source_size.height()) > MAX_PREVIEW_SIDE
        ):
            size = source_size.scaled(bounds, Qt.AspectRatioMode.KeepAspectRatio)
            reader.setScaledSize(QSize(max(1, size.width()), max(1, size.height())))
        self._base_pixmap = QPixmap.fromImage(reader.read())
        if max(self._base_pixmap.width(), self._base_pixmap.height()) > MAX_PREVIEW_SIDE:
            self._base_pixmap = self._base_pixmap.scaled(
                bounds,
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
        self.set_thumb_size(thumb_size)

    def _sync_selection_style(self, checked: bool) -> None:
        self.setProperty("selected", checked)
        repolish(self)

    def set_thumb_size(self, size: int, *, smooth: bool = True) -> None:
        """Resize the decoded preview for the current slider position."""
        if self._base_pixmap.isNull():
            self.image.setPixmap(QPixmap())
            self.image.setText("无法预览")
            return
        mode = (
            Qt.TransformationMode.SmoothTransformation
            if smooth
            else Qt.TransformationMode.FastTransformation
        )
        scaled = self._base_pixmap.scaled(
            QSize(size, size),
            Qt.AspectRatioMode.KeepAspectRatio,
            mode,
        )
        self.image.setText("")
        self.image.setPixmap(scaled)
        self.image.setMinimumSize(max(260, size), max(220, int(size * 0.75)))


class ReviewerDialog(QDialog):
    """Review duplicate groups side by side and remove unselected images safely."""

    def __init__(
        self,
        db: Database,
        settings: DedupeSettings,
        logger: logging.Logger,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.db = db
        self.settings = settings
        self.logger = logger
        self.group_ids = [int(row["id"]) for row in self.db.list_groups()]
        self.index = 0
        self.cards: list[ImageCard] = []
        self._delete_thread: ReviewDeleteThread | None = None
        self._close_requested = False

        self.setObjectName("reviewerRoot")
        self.setWindowTitle("MediaSlim · 重复图像人工审核")
        self.resize(1100, 720)
        self.setMinimumSize(760, 490)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(16, 16, 16, 16)
        outer.setSpacing(12)

        mode = "移入回收站" if self.settings.move_to_recycle_bin else "永久删除"
        toolbar = QFrame()
        toolbar.setObjectName("toolbarCard")
        toolbar_layout = QHBoxLayout(toolbar)
        toolbar_layout.setContentsMargins(16, 12, 16, 12)
        toolbar_layout.setSpacing(12)

        title_layout = QVBoxLayout()
        title_layout.setSpacing(2)
        title_layout.addWidget(text_label("重复图像人工审核", "pageTitle"))
        self.group_label = text_label("", "muted", wrap=True)
        title_layout.addWidget(self.group_label)
        title_layout.addWidget(
            text_label(f"勾选要保留的图像；确认后其余图像将{mode}。", "muted", wrap=True)
        )
        toolbar_layout.addLayout(title_layout, 1)

        zoom_label = text_label("预览尺寸", "muted")
        toolbar_layout.addWidget(zoom_label)

        self.slider = QSlider(Qt.Orientation.Horizontal)
        self.slider.setRange(280, MAX_PREVIEW_SIDE)
        self.slider.setValue(352)
        self.slider.setFixedWidth(144)
        self.slider.setAccessibleName("预览尺寸")
        zoom_label.setBuddy(self.slider)
        self.slider.valueChanged.connect(self._resize_cards)
        self.slider.sliderReleased.connect(self._redraw_cards)
        toolbar_layout.addWidget(self.slider)
        self._zoom_value = text_label(f"{self.slider.value()} px", "muted")
        toolbar_layout.addWidget(self._zoom_value)
        outer.addWidget(toolbar)

        self._image_scroll = QScrollArea()
        self._image_scroll.setWidgetResizable(True)
        self._image_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._image_scroll.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAsNeeded
        )

        self.container = QWidget()
        self.cards_layout = QHBoxLayout(self.container)
        self.cards_layout.setContentsMargins(2, 2, 2, 2)
        self.cards_layout.setSpacing(12)

        self._image_scroll.setWidget(self.container)
        outer.addWidget(self._image_scroll, 1)

        action_bar = QFrame()
        action_bar.setObjectName("actionBar")
        actions = QVBoxLayout(action_bar)
        actions.setContentsMargins(12, 8, 12, 8)
        actions.setSpacing(6)
        self._feedback = text_label("", "notice", wrap=True)
        self._feedback.hide()
        actions.addWidget(self._feedback)
        self._working = QProgressBar()
        self._working.setObjectName("thinProgress")
        self._working.setRange(0, 0)
        self._working.setTextVisible(False)
        self._working.setAccessibleName("正在处理本组")
        self._working.hide()
        actions.addWidget(self._working)

        buttons = FlowLayout(h_spacing=8, v_spacing=6)
        actions.addLayout(buttons)

        self.prev_btn = text_button("上一组", icon_name="step_prev")
        self.next_btn = text_button("下一组", icon_name="step_next")
        self.best_btn = text_button("只保留最大文件")
        buttons.addWidget(self.prev_btn)
        buttons.addWidget(self.next_btn)
        buttons.addWidget(self.best_btn)

        self.selection_label = text_label("", "muted")
        buttons.addWidget(self.selection_label)

        self.close_btn = text_button("关闭")
        self.confirm_btn = text_button("确认本组", "primaryButton")
        self.confirm_btn.setAutoDefault(False)
        buttons.addWidget(self.close_btn)
        buttons.addWidget(self.confirm_btn)
        outer.addWidget(action_bar)

        self.prev_btn.clicked.connect(self.prev_group)
        self.next_btn.clicked.connect(self.next_group)
        self.best_btn.clicked.connect(self.select_best)
        self.confirm_btn.clicked.connect(self.confirm_group)
        self.close_btn.clicked.connect(self.accept)
        self.prev_btn.setToolTip("上一组（Alt+←）")
        self.next_btn.setToolTip("下一组（Alt+→）")
        self._previous_shortcut = QShortcut(QKeySequence("Alt+Left"), self)
        self._next_shortcut = QShortcut(QKeySequence("Alt+Right"), self)
        self._previous_shortcut.activated.connect(self.prev_group)
        self._next_shortcut.activated.connect(self.next_group)

        self.load_group()

    def _clear_cards(self) -> None:
        while self.cards_layout.count():
            item = self.cards_layout.takeAt(0)
            widget = item.widget() if item is not None else None
            if widget:
                widget.deleteLater()
        self.cards.clear()

    def _update_selection_summary(self) -> None:
        selected = sum(1 for card in self.cards if card.check.isChecked())
        total = len(self.cards)
        self.selection_label.setText(
            f"保留 {selected} / {total} 张" if total else "没有可审核图像"
        )
        will_delete = max(0, total - selected)
        if total == 0:
            self.confirm_btn.setText("确认本组")
            self.confirm_btn.setObjectName("primaryButton")
        elif selected == 0:
            self.confirm_btn.setText("请至少保留 1 项")
            self.confirm_btn.setObjectName("dangerButton")
        elif will_delete > 0:
            self.confirm_btn.setText(f"保留所选并清理 {will_delete} 项")
            self.confirm_btn.setObjectName("dangerButton")
        else:
            self.confirm_btn.setText("全部保留并完成本组")
            self.confirm_btn.setObjectName("primaryButton")
        repolish(self.confirm_btn)

    def load_group(self) -> None:
        self._feedback.hide()
        self._clear_cards()

        if not self.group_ids:
            self.group_label.setText("没有待审核分组")
            self.confirm_btn.setEnabled(False)
            self.prev_btn.setEnabled(False)
            self.next_btn.setEnabled(False)
            self.best_btn.setEnabled(False)
            self._update_selection_summary()
            return

        self.confirm_btn.setEnabled(True)
        self.prev_btn.setEnabled(len(self.group_ids) > 1)
        self.next_btn.setEnabled(len(self.group_ids) > 1)
        self.best_btn.setEnabled(True)

        self.index = max(0, min(self.index, len(self.group_ids) - 1))
        gid = self.group_ids[self.index]
        rows = list(self.db.get_group(gid))

        legacy = any(row["mtime_ns"] is None for row in rows)
        self.group_label.setText(
            f"第 {self.index + 1} / {len(self.group_ids)} 组"
            f" · {len(rows)} 张图像"
            f" · 编号 {gid}"
            + (" · 旧版审核记录，删除前需重新扫描" if legacy else "")
        )

        for row in rows:
            card = ImageCard(row, self.slider.value())
            card.check.toggled.connect(self._update_selection_summary)
            self.cards.append(card)
            self.cards_layout.addWidget(card, 1)

        self.cards_layout.addStretch(0)
        self.select_best()
        self._image_scroll.horizontalScrollBar().setValue(0)
        self._image_scroll.verticalScrollBar().setValue(0)

    def select_best(self) -> None:
        if not self.cards:
            self._update_selection_summary()
            return
        best = max(self.cards, key=lambda card: int(card.row["file_size"]))
        for card in self.cards:
            card.check.setChecked(card is best)
        self._update_selection_summary()

    def _resize_cards(self, value: int) -> None:
        self._zoom_value.setText(f"{value} px")
        for card in self.cards:
            card.set_thumb_size(value, smooth=not self.slider.isSliderDown())

    def _redraw_cards(self) -> None:
        for card in self.cards:
            card.set_thumb_size(self.slider.value())

    def prev_group(self) -> None:
        if len(self.group_ids) > 1 and self._delete_thread is None:
            self.index = (self.index - 1) % len(self.group_ids)
            self.load_group()

    def next_group(self) -> None:
        if len(self.group_ids) > 1 and self._delete_thread is None:
            self.index = (self.index + 1) % len(self.group_ids)
            self.load_group()

    def confirm_group(self) -> None:
        if not self.group_ids or self._delete_thread is not None:
            return
        selected = {
            int(card.row["id"]) for card in self.cards if card.check.isChecked()
        }
        if not selected:
            self._show_feedback("至少勾选一张要保留的图像。", error=True)
            return
        gid = self.group_ids[self.index]
        rows = list(self.db.get_group(gid))
        will_delete = len(rows) - len(selected)

        if will_delete:
            mode = "移入回收站" if self.settings.move_to_recycle_bin else "永久删除"
            confirm_label = f"{mode} {will_delete} 项"
            if not confirm_destructive(
                self,
                "确认清理图像",
                f"本组将保留 {len(selected)} 张，{mode} {will_delete} 张。\n是否继续？",
                confirm_label,
            ):
                return

        worker = ReviewDeleteThread(
            self.db, gid, rows, selected, self.settings.move_to_recycle_bin, self.logger
        )
        self._delete_thread = worker
        self._set_delete_busy(True)
        self._show_feedback("正在处理本组…")
        worker.finished.connect(self._on_group_processed)
        worker.finished.connect(worker.deleteLater)
        worker.start()

    def _set_delete_busy(self, busy: bool) -> None:
        self._working.setVisible(busy)
        self.confirm_btn.setEnabled(not busy)
        self.close_btn.setEnabled(not busy)
        self.best_btn.setEnabled(not busy)
        for button in (self.prev_btn, self.next_btn):
            button.setEnabled(not busy and len(self.group_ids) > 1)
        for card in self.cards:
            card.check.setEnabled(not busy)

    def _show_feedback(self, message: str, *, error: bool = False) -> None:
        self._feedback.setProperty("error", error)
        self._feedback.setText(message)
        self._feedback.show()
        repolish(self._feedback)

    @Slot()
    def _on_group_processed(self) -> None:
        worker = self._delete_thread
        self._delete_thread = None
        self._set_delete_busy(False)
        if worker is None:
            return
        stats = worker.result
        if stats is None:
            self._show_feedback(
                f"本组处理失败，审核记录已保留：{worker.error}",
                error=True,
            )
        elif stats.errors:
            self._show_feedback(
                f"已处理 {stats.count} 张，检测到 {stats.errors} 项错误。"
                "审核组已保留，请在设置中查看运行日志。",
                error=True,
            )
        else:
            self.group_ids.pop(self.index)
            self.load_group()
            self._show_feedback(
                f"上一组已处理 {stats.count} 张 · {format_bytes(stats.bytes)}"
            )
        if self._close_requested:
            self.reject()

    def reject(self) -> None:
        if self._delete_thread is None:
            super().reject()
        else:
            self._close_requested = True
