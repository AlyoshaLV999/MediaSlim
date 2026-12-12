"""Side-by-side manual review dialog for duplicate video groups."""

from __future__ import annotations

import logging
import sqlite3
from pathlib import Path

from PySide6.QtCore import Qt, QUrl, Signal, Slot
from PySide6.QtGui import QDesktopServices, QKeySequence, QPixmap, QShortcut
from PySide6.QtWidgets import (
    QCheckBox,
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QProgressBar,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from mediaslim.db.database import Database
from mediaslim.dedupe.video_config import VideoDedupeSettings
from mediaslim.dedupe.video_fingerprint import video_quality_key
from mediaslim.dedupe.video_workers import VideoReviewDeleteThread
from mediaslim.ui.components import FlowLayout, confirm_destructive
from mediaslim.ui.dedupe_reviewer import format_bytes
from mediaslim.ui.theme import repolish, text_button, text_label


def _format_duration_short(seconds: float) -> str:
    total = max(0, int(round(seconds)))
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes}:{secs:02d}"


class VideoCard(QFrame):
    """Card presenting a duplicate video's contact sheet, clarity specs, and keep toggle."""

    def __init__(
        self,
        row: sqlite3.Row,
        *,
        recommended: bool,
        recommended_text: str = "推荐保留 · 最高清晰度",
    ) -> None:
        super().__init__()
        self.row = row
        self.setObjectName("imageCard")
        self.setProperty("selected", False)
        self.setMinimumWidth(420)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 14, 14, 14)
        layout.setSpacing(8)

        top_row = QHBoxLayout()
        top_row.setSpacing(8)
        name = text_label(Path(row["path"]).name, "fileName", wrap=True)
        top_row.addWidget(name, 1)
        if recommended:
            badge = text_label(recommended_text, "recommendBadge")
            top_row.addWidget(badge, 0, Qt.AlignmentFlag.AlignTop)
        layout.addLayout(top_row)

        preview = QLabel()
        preview.setObjectName("imagePreview")
        preview.setAlignment(Qt.AlignmentFlag.AlignCenter)
        preview.setMinimumHeight(90)
        jpg = row["preview_jpg"]
        pixmap = QPixmap()
        if isinstance(jpg, (bytes, bytearray)) and jpg and pixmap.loadFromData(bytes(jpg)):
            scaled = pixmap.scaledToWidth(480, Qt.TransformationMode.SmoothTransformation)
            preview.setPixmap(scaled)
        else:
            preview.setText("暂无多帧缩略预览")
        layout.addWidget(preview)

        fps_val = float(row["fps"] or 0.0)
        bitrate_val = int(row["bitrate"] or 0)
        codec_val = str(row["codec"] or "未知").upper()
        bitrate_text = (
            f"{bitrate_val / 1_000_000:.2f} Mbps"
            if bitrate_val >= 1_000_000
            else (f"{bitrate_val // 1000} kbps" if bitrate_val > 0 else "未知码率")
        )
        specs = text_label(
            f"{row['width']} × {row['height']} · "
            f"{f'{fps_val:.2f}'.rstrip('0').rstrip('.') if fps_val > 0 else '?'} fps · "
            f"{codec_val} · {bitrate_text} · "
            f"{_format_duration_short(float(row['duration']))} · "
            f"{format_bytes(int(row['file_size']))}",
            "muted",
            wrap=True,
        )
        layout.addWidget(specs)

        action_row = QHBoxLayout()
        action_row.setSpacing(8)
        self.check = QCheckBox("保留这条视频")
        self.check.setAccessibleName(f"保留 {Path(row['path']).name}")
        self.check.toggled.connect(self._sync_selection_style)
        action_row.addWidget(self.check)
        action_row.addStretch(1)
        play_btn = text_button("播放原视频", icon_name="play")
        play_btn.setToolTip("使用系统默认播放器打开该视频以对比清晰度")
        play_btn.clicked.connect(
            lambda _checked=False, p=row["path"]: QDesktopServices.openUrl(QUrl.fromLocalFile(p))
        )
        action_row.addWidget(play_btn)
        layout.addLayout(action_row)

        path_label = text_label(row["path"], "imagePath", wrap=True)
        path_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        layout.addWidget(path_label)

    def _sync_selection_style(self, checked: bool) -> None:
        self.setProperty("selected", checked)
        repolish(self)


class VideoReviewerDialog(QDialog):
    """Review duplicate video groups and safely remove unwanted copies."""

    compare_requested = Signal(str, str, float)

    def __init__(
        self,
        db: Database,
        settings: VideoDedupeSettings,
        logger: logging.Logger,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.db = db
        self.settings = settings
        self.logger = logger
        self.group_ids = [int(row["id"]) for row in self.db.list_video_groups()]
        self.index = 0
        self.cards: list[VideoCard] = []
        self._delete_thread: VideoReviewDeleteThread | None = None
        self._close_requested = False

        self.setObjectName("reviewerRoot")
        self.setWindowTitle("MediaSlim · 重复视频人工审核")
        self.resize(1120, 720)
        self.setMinimumSize(780, 500)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(16, 16, 16, 16)
        outer.setSpacing(12)

        mode = "移入回收站" if self.settings.move_to_recycle_bin else "永久删除"
        default_pick = "最小清晰度" if self.settings.keep_lowest else "最高清晰度"
        toolbar = QFrame()
        toolbar.setObjectName("toolbarCard")
        toolbar_layout = QHBoxLayout(toolbar)
        toolbar_layout.setContentsMargins(16, 12, 16, 12)
        toolbar_layout.setSpacing(8)
        title_layout = QVBoxLayout()
        title_layout.setSpacing(2)
        title_layout.addWidget(text_label("重复视频人工审核", "pageTitle"))
        self.group_label = text_label("", "muted", wrap=True)
        title_layout.addWidget(self.group_label)
        title_layout.addWidget(
            text_label(
                f"按清晰度（分辨率 → 帧率 → 码率 → 文件大小）降序排列，默认勾选{default_pick}；确认后其余版本将{mode}。",
                "muted",
                wrap=True,
            )
        )
        toolbar_layout.addLayout(title_layout, 1)
        outer.addWidget(toolbar)

        self._scroll = QScrollArea()
        self._scroll.setWidgetResizable(True)
        self._scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)

        self.container = QWidget()
        self.cards_layout = QHBoxLayout(self.container)
        self.cards_layout.setContentsMargins(2, 2, 2, 2)
        self.cards_layout.setSpacing(12)
        self._scroll.setWidget(self.container)
        outer.addWidget(self._scroll, 1)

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
        self._working.setAccessibleName("正在处理本组视频")
        self._working.hide()
        actions.addWidget(self._working)

        buttons = FlowLayout(h_spacing=8, v_spacing=6)
        actions.addLayout(buttons)

        self.prev_btn = text_button("上一组", icon_name="step_prev")
        self.next_btn = text_button("下一组", icon_name="step_next")
        self.best_btn = text_button("只保留最高清晰度")
        self.lowest_btn = text_button("只保留最小清晰度")
        self.compare_btn = text_button("转到效果对比", icon_name="compare")
        self.compare_btn.setToolTip(
            "勾选 2 条视频（或勾选 1 条后与另一条对比），跳转到「效果对比」模块逐帧对比"
        )
        buttons.addWidget(self.prev_btn)
        buttons.addWidget(self.next_btn)
        buttons.addWidget(self.best_btn)
        buttons.addWidget(self.lowest_btn)
        buttons.addWidget(self.compare_btn)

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
        self.lowest_btn.clicked.connect(self.select_lowest)
        self.compare_btn.clicked.connect(self.compare_selected)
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
            f"保留 {selected} / {total} 条" if total else "没有可审核视频"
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
            self.group_label.setText("没有待审核的重复视频分组")
            self.confirm_btn.setEnabled(False)
            self.prev_btn.setEnabled(False)
            self.next_btn.setEnabled(False)
            self.best_btn.setEnabled(False)
            self.lowest_btn.setEnabled(False)
            self.compare_btn.setEnabled(False)
            self._update_selection_summary()
            return

        self.confirm_btn.setEnabled(True)
        self.prev_btn.setEnabled(len(self.group_ids) > 1)
        self.next_btn.setEnabled(len(self.group_ids) > 1)
        self.best_btn.setEnabled(True)
        self.lowest_btn.setEnabled(True)

        self.index = max(0, min(self.index, len(self.group_ids) - 1))
        gid = self.group_ids[self.index]
        rows = list(self.db.get_video_group(gid))
        self.compare_btn.setEnabled(len(rows) >= 2)
        self.group_label.setText(
            f"第 {self.index + 1} / {len(self.group_ids)} 组 · {len(rows)} 条视频 · 编号 {gid}"
        )

        if self.settings.keep_lowest:
            target_row = min(rows, key=video_quality_key) if rows else None
            recommended_text = "推荐保留 · 最小清晰度"
        else:
            target_row = max(rows, key=video_quality_key) if rows else None
            recommended_text = "推荐保留 · 最高清晰度"
        for row in rows:
            card = VideoCard(
                row,
                recommended=(row is target_row),
                recommended_text=recommended_text,
            )
            card.check.toggled.connect(self._update_selection_summary)
            self.cards.append(card)
            self.cards_layout.addWidget(card, 1)

        self.cards_layout.addStretch(0)
        if self.settings.keep_lowest:
            self.select_lowest()
        else:
            self.select_best()
        self._scroll.horizontalScrollBar().setValue(0)
        self._scroll.verticalScrollBar().setValue(0)

    def _select_single(self, picker) -> None:
        if not self.cards:
            self._update_selection_summary()
            return
        target = picker(self.cards, key=lambda card: video_quality_key(card.row))
        for card in self.cards:
            card.check.setChecked(card is target)
        self._update_selection_summary()

    def select_best(self) -> None:
        self._select_single(max)

    def select_lowest(self) -> None:
        self._select_single(min)

    def compare_selected(self) -> None:
        if len(self.cards) < 2 or self._delete_thread is not None:
            self._show_feedback("至少需要 2 条视频才能进行效果对比。", error=True)
            return
        checked = [card for card in self.cards if card.check.isChecked()]
        if len(checked) == 2:
            first, second = checked[0], checked[1]
        elif len(checked) == 1:
            first = checked[0]
            second = next(card for card in self.cards if card is not first)
        else:
            first, second = self.cards[0], self.cards[1]

        source_path = Path(str(first.row["path"]))
        output_path = Path(str(second.row["path"]))
        if not source_path.is_file() or not output_path.is_file():
            self._show_feedback("所选对比视频文件不存在，无法跳转对比。", error=True)
            return
        fps = float(first.row["fps"] or second.row["fps"] or 0.0)
        self.compare_requested.emit(str(source_path), str(output_path), fps)
        self.accept()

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
            self._show_feedback("至少勾选一条要保留的视频。", error=True)
            return
        gid = self.group_ids[self.index]
        rows = list(self.db.get_video_group(gid))
        will_delete = len(rows) - len(selected)
        if will_delete:
            mode = "移入回收站" if self.settings.move_to_recycle_bin else "永久删除"
            confirm_label = f"{mode} {will_delete} 条"
            if not confirm_destructive(
                self,
                "确认清理视频",
                f"本组将保留 {len(selected)} 条，{mode} {will_delete} 条。\n是否继续？",
                confirm_label,
            ):
                return

        worker = VideoReviewDeleteThread(
            self.db, gid, rows, selected, self.settings.move_to_recycle_bin, self.logger
        )
        self._delete_thread = worker
        self._set_delete_busy(True)
        self._show_feedback("正在处理本组视频…")
        worker.finished.connect(self._on_group_processed)
        worker.finished.connect(worker.deleteLater)
        worker.start()

    def _set_delete_busy(self, busy: bool) -> None:
        self._working.setVisible(busy)
        self.confirm_btn.setEnabled(not busy)
        self.close_btn.setEnabled(not busy)
        self.best_btn.setEnabled(not busy)
        self.lowest_btn.setEnabled(not busy)
        self.compare_btn.setEnabled(not busy and len(self.cards) >= 2)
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
                f"已处理 {stats.count} 条，检测到 {stats.errors} 项错误。"
                "审核组已保留，请在设置中查看运行日志。",
                error=True,
            )
        else:
            self.group_ids.pop(self.index)
            self.load_group()
            self._show_feedback(
                f"上一组已清理 {stats.count} 条 · 释放 {format_bytes(stats.bytes)}"
            )
        if self._close_requested:
            self.reject()

    def reject(self) -> None:
        if self._delete_thread is None:
            super().reject()
        else:
            self._close_requested = True
