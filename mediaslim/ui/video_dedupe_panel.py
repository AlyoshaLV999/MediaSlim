"""Unified video deduplication page (scan, multi-frame verify, clarity review)."""

from __future__ import annotations

import logging
import time
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path

from PySide6.QtCore import QEventLoop, QPoint, QSignalBlocker, Qt, QThread, QUrl, Signal, Slot
from PySide6.QtGui import QDesktopServices, QResizeEvent
from PySide6.QtWidgets import (
    QAbstractItemView,
    QBoxLayout,
    QCheckBox,
    QComboBox,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QMenu,
    QProgressBar,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from mediaslim.db.database import Database
from mediaslim.dedupe.deletion import DeleteStats
from mediaslim.dedupe.scanner import ScanProgress, ScanResult
from mediaslim.dedupe.video_config import VideoDedupeSettings
from mediaslim.dedupe.video_scanner import VideoScanner
from mediaslim.dedupe.video_workers import VideoDeleteWorker, VideoScanWorker
from mediaslim.ui.components import (
    EmptyState,
    FlowLayout,
    PageHeader,
    SurfaceCard,
    confirm_destructive,
    enable_file_drop,
)
from mediaslim.ui.dedupe_reviewer import format_bytes
from mediaslim.ui.dedupe_stages import ScanStepCard, StageSpec, format_finish_time
from mediaslim.ui.theme import page_scroll, repolish, text_button, text_label
from mediaslim.ui.video_dedupe_reviewer import VideoReviewerDialog
from mediaslim.ui.video_dedupe_settings_dialog import VideoDedupeSettingsDialog

VIDEO_STAGE_SPECS = (
    StageSpec("discover", "索引视频", "遍历目录并识别常见视频文件", 2.0),
    StageSpec("fingerprint", "抽帧指纹", "顺序预读与多时间点抽帧，计算 pHash 与直方图", 24.0),
    StageSpec("persist", "保存索引", "将视频指纹与缩略预览写入本地数据库", 2.0),
    StageSpec("candidate", "候选检索", "按时长、宽高比与多帧 pHash 向量化筛选候选对", 2.0),
    StageSpec("verify", "帧序列验证", "比对多帧 pHash、直方图、MAE 与 SSIM", 4.0),
    StageSpec("group", "安全分组", "构建两两匹配安全组并按清晰度降序排序", 2.0),
)


class VideoDedupePanel(QWidget):
    """Scan folders for multi-resolution duplicate videos and keep the clearest version."""

    status_message = Signal(str)
    settings_changed = Signal()
    groups_changed = Signal(int)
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
        self.scanner = VideoScanner(self.db, self.settings, self.logger)
        self._scan_thread: QThread | None = None
        self._scan_worker: VideoScanWorker | None = None
        self.delete_thread: QThread | None = None
        self.delete_worker: VideoDeleteWorker | None = None
        self._review_dialog: VideoReviewerDialog | None = None
        self._scan_stopping = False
        self._task_busy = False
        self._group_count = 0

        self.stage_cards: dict[str, ScanStepCard] = {}
        self.stage_estimates = {spec.key: spec.baseline_seconds for spec in VIDEO_STAGE_SPECS}
        self.stage_started: dict[str, float] = {}
        self.scan_started_at: float | None = None

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        outer.addWidget(page_scroll(self._build_body()), 1)
        outer.addWidget(self._build_task_panel())

        self._update_folder_count()
        self._update_review_mode()
        self.refresh_stats()

    def _build_body(self) -> QWidget:
        page = QWidget()
        page.setObjectName("page")
        layout = QVBoxLayout(page)
        layout.setContentsMargins(16, 10, 16, 10)
        layout.setSpacing(8)

        self.params_btn = text_button("高级参数…", icon_name="settings")
        self.params_btn.clicked.connect(self.open_settings_dialog)
        self.scan_btn = text_button("开始扫描", "primaryButton", "scan")
        self.scan_btn.clicked.connect(self.start_scan)
        layout.addWidget(
            PageHeader(
                "视频去重",
                "多时间点抽帧感知哈希比对，自动识别同一视频的不同清晰度版本，保留最高清晰度。",
                actions=[self.params_btn, self.scan_btn],
                compact=True,
            )
        )

        summary_card = SurfaceCard(
            "待审核重复视频",
            margins=(12, 8, 12, 8),
            spacing=5,
        )
        summary = summary_card.body_layout
        metrics = QHBoxLayout()
        metrics.setSpacing(10)
        self._groups_number = text_label("0", "metric")
        self._videos_number = text_label("0", "metric")
        self._reclaim_label = text_label("0 B", "metric")
        for caption, value in (
            ("重复视频组", self._groups_number),
            ("组内视频", self._videos_number),
            ("预计可释放", self._reclaim_label),
        ):
            metric_card = SurfaceCard(
                caption,
                object_name="metricPanel",
                margins=(10, 6, 10, 6),
                spacing=2,
            )
            value.setAccessibleName(caption)
            metric_card.body_layout.insertWidget(0, value)
            metrics.addWidget(metric_card, 1)
        summary.addLayout(metrics)

        self._review_mode = text_label("", "muted", wrap=True)
        summary.addWidget(self._review_mode)

        actions = FlowLayout(h_spacing=8, v_spacing=6)
        self.review_btn = text_button("人工审核", "primaryButton", "review")
        strategy_box = QWidget()
        strategy_layout = QHBoxLayout(strategy_box)
        strategy_layout.setContentsMargins(0, 0, 0, 0)
        strategy_layout.setSpacing(6)
        strategy_label = QLabel("保留策略")
        self.keep_mode_combo = QComboBox()
        self.keep_mode_combo.setAccessibleName("自动保留清晰度策略")
        self.keep_mode_combo.addItem("保留最高清晰度", "highest")
        self.keep_mode_combo.addItem("保留最小清晰度", "lowest")
        self.keep_mode_combo.currentIndexChanged.connect(self._keep_mode_changed)
        strategy_label.setBuddy(self.keep_mode_combo)
        strategy_layout.addWidget(strategy_label)
        strategy_layout.addWidget(self.keep_mode_combo)
        self.delete_btn = text_button("自动清理重复…", "dangerButton")
        self.delete_btn.setToolTip("按所选保留策略自动清理重复视频（执行前会要求再次确认）")
        self.review_btn.clicked.connect(self.open_reviewer)
        self.delete_btn.clicked.connect(self.auto_delete)
        actions.addWidget(self.review_btn)
        actions.addWidget(strategy_box)
        actions.addWidget(self.delete_btn)
        summary.addLayout(actions)
        layout.addWidget(summary_card)

        self.content_layout = QBoxLayout(QBoxLayout.Direction.LeftToRight)
        self.content_layout.setSpacing(10)
        layout.addLayout(self.content_layout, 1)

        sources_card = SurfaceCard("扫描目录", margins=(12, 8, 12, 8), spacing=6)
        source_layout = sources_card.body_layout
        self.folder_count = text_label("0 个目录", "muted")
        source_layout.addWidget(self.folder_count)

        controls = FlowLayout(h_spacing=8, v_spacing=6)
        add_btn = text_button("添加文件夹", icon_name="add")
        self._remove_btn = text_button("移除")
        self._clear_btn = text_button("清空")
        for action in (add_btn, self._remove_btn, self._clear_btn):
            controls.addWidget(action)
        source_layout.addLayout(controls)

        self._folders = QStackedWidget()
        self.folder_list = QListWidget()
        self.folder_list.setAccessibleName("视频去重扫描目录")
        self.folder_list.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.folder_list.setTextElideMode(Qt.TextElideMode.ElideMiddle)
        self.folder_list.setUniformItemSizes(True)
        self.folder_list.itemSelectionChanged.connect(self._update_action_states)
        self.folder_list.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.folder_list.customContextMenuRequested.connect(self._show_folder_menu)
        self._folders.addWidget(self.folder_list)

        empty_add = text_button("添加文件夹", "primaryButton", "folder")
        empty_add.clicked.connect(self.add_folder)
        empty = EmptyState(
            "folder",
            "尚未添加视频目录",
            "添加一个或多个包含视频的文件夹开始扫描，也可以直接拖放文件夹到此处。",
            [empty_add],
        )
        self._folders.addWidget(empty)
        self._folders.setMinimumHeight(max(168, empty.minimumSizeHint().height() + 4))
        source_layout.addWidget(self._folders, 1)

        self.subfolders = QCheckBox("扫描子文件夹")
        self.subfolders.setChecked(self.settings.include_subfolders)
        source_layout.addWidget(self.subfolders)
        add_btn.clicked.connect(self.add_folder)
        self._remove_btn.clicked.connect(self.remove_folder)
        self._clear_btn.clicked.connect(self.clear_folders)
        self.subfolders.toggled.connect(self._subfolders_changed)

        stages_card = SurfaceCard("扫描阶段", margins=(12, 8, 12, 8), spacing=4)
        stages_layout = stages_card.body_layout
        for index, spec in enumerate(VIDEO_STAGE_SPECS):
            step = ScanStepCard(index, spec)
            self.stage_cards[spec.key] = step
            stages_layout.addWidget(step)
        stages_layout.addStretch(1)

        self.content_layout.addWidget(sources_card, 1)
        self.content_layout.addWidget(stages_card, 2)
        self._scan_controls = (add_btn, self.folder_list, self.subfolders, self.params_btn)

        enable_file_drop(
            self,
            self._add_folders,
            accept_files=False,
            accept_dirs=True,
            extra_targets=[page, self.folder_list.viewport(), empty],
        )
        return page

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        if hasattr(self, "content_layout"):
            direction = (
                QBoxLayout.Direction.TopToBottom
                if self.width() < 960
                else QBoxLayout.Direction.LeftToRight
            )
            if self.content_layout.direction() != direction:
                self.content_layout.setDirection(direction)

    def _build_task_panel(self) -> QFrame:
        panel = QFrame()
        panel.setObjectName("taskPanel")
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(16, 8, 16, 8)
        layout.setSpacing(4)
        topline = QHBoxLayout()
        self.status = text_label("就绪", "statusMain")
        self.total_eta = text_label("", "muted")
        topline.addWidget(self.status)
        topline.addStretch(1)
        topline.addWidget(self.total_eta)
        layout.addLayout(topline)
        self.progress = QProgressBar()
        self.progress.setObjectName("thinProgress")
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        self.progress.setAccessibleName("视频去重扫描进度")
        self.progress.setTextVisible(False)
        layout.addWidget(self.progress)
        self.status_meta = text_label("添加视频目录后即可开始扫描。", "statusMeta", wrap=True)
        layout.addWidget(self.status_meta)
        return panel

    def _show_folder_menu(self, pos: QPoint) -> None:
        item = self.folder_list.itemAt(pos)
        if item is not None and not item.isSelected():
            self.folder_list.setCurrentItem(item)
        selected = self.folder_list.selectedItems()
        if not selected:
            return
        menu = QMenu(self.folder_list)
        open_act = menu.addAction("打开文件夹")
        open_act.triggered.connect(
            lambda: QDesktopServices.openUrl(QUrl.fromLocalFile(selected[0].text()))
        )
        remove_act = menu.addAction("移除选中")
        remove_act.setEnabled(not self._task_busy)
        remove_act.triggered.connect(self.remove_folder)
        menu.exec(self.folder_list.viewport().mapToGlobal(pos))

    def set_move_to_recycle_bin(self, enabled: bool) -> None:
        self.settings.move_to_recycle_bin = enabled
        self._update_review_mode()

    def _subfolders_changed(self, checked: bool) -> None:
        self.settings.include_subfolders = checked
        self.settings_changed.emit()

    def _keep_mode_changed(self) -> None:
        mode = str(self.keep_mode_combo.currentData() or "highest")
        if mode == self.settings.keep_mode:
            return
        self.settings.keep_mode = mode
        self._update_review_mode()
        self.refresh_stats()
        self.settings_changed.emit()

    def _update_review_mode(self) -> None:
        recycle = self.settings.move_to_recycle_bin
        keep_lowest = self.settings.keep_lowest
        index = self.keep_mode_combo.findData(self.settings.keep_mode)
        if index >= 0 and self.keep_mode_combo.currentIndex() != index:
            with QSignalBlocker(self.keep_mode_combo):
                self.keep_mode_combo.setCurrentIndex(index)
        self.delete_btn.setText(
            "自动清理重复（留最小）…" if keep_lowest else "自动清理重复（留最高）…"
        )
        strategy = (
            "最小清晰度（分辨率 → 帧率 → 码率 → 文件体积最小）"
            if keep_lowest
            else "最高清晰度（分辨率 → 帧率 → 码率 → 文件体积）"
        )
        self._review_mode.setText(
            f"删除方式：{'移入系统回收站' if recycle else '永久删除'}。"
            f"当前自动保留策略：{strategy}（点击“人工审核”可逐组预览或对比）。"
        )

    def _update_action_states(self) -> None:
        idle = not self._task_busy
        self.scan_btn.setEnabled(
            (idle and self.folder_list.count() > 0)
            or (self._scan_thread is not None and not self._scan_stopping)
        )
        self._remove_btn.setEnabled(idle and bool(self.folder_list.selectedItems()))
        self._clear_btn.setEnabled(idle and self.folder_list.count() > 0)
        self.review_btn.setEnabled(idle and self._group_count > 0)
        self.keep_mode_combo.setEnabled(idle)
        self.delete_btn.setEnabled(idle and self._group_count > 0)

    def _update_folder_count(self) -> None:
        count = self.folder_list.count()
        self.folder_count.setText(f"{count} 个目录")
        self._folders.setCurrentIndex(0 if count else 1)
        self._update_action_states()

    def _add_folders(self, paths: list[Path]) -> None:
        if self._task_busy:
            return
        existing = {
            self.folder_list.item(i).text() for i in range(self.folder_list.count())
        }
        added = 0
        for path in paths:
            if not path.is_dir():
                continue
            folder = str(path)
            if folder not in existing:
                existing.add(folder)
                item = QListWidgetItem(folder)
                item.setToolTip(folder)
                self.folder_list.addItem(item)
                added += 1
                self.logger.info("Video dedupe folder added: %s", folder)
        if added:
            self._update_folder_count()

    def add_folder(self) -> None:
        if self._task_busy:
            return
        folder = QFileDialog.getExistingDirectory(self, "选择视频文件夹")
        if folder:
            self._add_folders([Path(folder)])

    def remove_folder(self) -> None:
        if self._task_busy:
            return
        for item in self.folder_list.selectedItems():
            self.folder_list.takeItem(self.folder_list.row(item))
        self._update_folder_count()

    def clear_folders(self) -> None:
        if self._task_busy:
            return
        self.folder_list.clear()
        self._update_folder_count()

    def open_settings_dialog(self) -> bool:
        if self._task_busy:
            self.status_message.emit("视频去重任务进行中，暂时不能修改高级参数")
            return False
        draft = replace(self.settings)
        dialog = VideoDedupeSettingsDialog(draft, self)
        try:
            if dialog.exec():
                dialog.apply()
                self.settings = draft
                self.scanner.settings = draft
                with QSignalBlocker(self.subfolders):
                    self.subfolders.setChecked(draft.include_subfolders)
                self._update_review_mode()
                self.refresh_stats()
                self.settings_changed.emit()
                self.status_message.emit("视频去重高级参数已保存")
                return True
        finally:
            dialog.deleteLater()
        return False

    def _reset_scan_timeline(self) -> None:
        self.stage_estimates = {spec.key: spec.baseline_seconds for spec in VIDEO_STAGE_SPECS}
        self.stage_started.clear()
        self.scan_started_at = time.monotonic()
        for card in self.stage_cards.values():
            card.reset()
        self._recalculate_timeline()

    def _recalculate_timeline(self) -> None:
        now_wall = datetime.now()
        now_mono = time.monotonic()
        finish_cursor = now_wall
        for spec in VIDEO_STAGE_SPECS:
            card = self.stage_cards[spec.key]
            if card.state in {"done", "failed", "skipped"}:
                continue
            estimate_total = self.stage_estimates[spec.key]
            remaining = estimate_total
            if card.state == "active" and spec.key in self.stage_started:
                elapsed = max(0.0, now_mono - self.stage_started[spec.key])
                estimate_total = max(estimate_total, elapsed)
                remaining = max(0.0, estimate_total - elapsed)
            finish_cursor += timedelta(seconds=remaining)
            card.set_estimate(estimate_total, finish_cursor)
        if self.scan_started_at is not None:
            self.total_eta.setText(f"预计全部完成 {format_finish_time(finish_cursor)}")

    def _set_task_busy(self, busy: bool) -> None:
        self._task_busy = busy
        for widget in self._scan_controls:
            widget.setEnabled(not busy)
        self._update_action_states()

    def _request_scan_stop(self) -> None:
        if self._scan_stopping:
            return
        self._scan_stopping = True
        self.scanner.stop()
        self.scan_btn.setEnabled(False)
        self.scan_btn.setText("正在停止…")
        self.status.setText("正在停止扫描")
        self.status_meta.setText("正在等待当前视频抽帧任务安全结束…")
        self.total_eta.setText("正在停止")

    def start_scan(self) -> None:
        if self.delete_thread is not None:
            return
        if self._scan_thread is not None:
            if self._scan_thread.isRunning():
                self._request_scan_stop()
            return
        folders = [
            self.folder_list.item(i).text() for i in range(self.folder_list.count())
        ]
        if not folders:
            return
        self.scanner.settings = self.settings
        self.scanner.reset_stop()
        self._scan_stopping = False
        self.scan_btn.setEnabled(True)
        self.scan_btn.setText("停止扫描")
        self.scan_btn.setObjectName("dangerButton")
        repolish(self.scan_btn)
        self._set_task_busy(True)
        self.progress.setValue(0)
        self.status.setText("正在启动视频扫描")
        self.status_meta.setText("正在准备视频抽帧线程…")
        self._reset_scan_timeline()

        self._scan_thread = QThread(self)
        self._scan_worker = VideoScanWorker(self.scanner, folders)
        self._scan_worker.moveToThread(self._scan_thread)
        self._scan_thread.started.connect(self._scan_worker.run)
        self._scan_worker.progress.connect(self.on_progress)
        self._scan_worker.done.connect(self.on_scan_done)
        self._scan_worker.failed.connect(self.on_scan_failed)
        self._scan_worker.done.connect(self._scan_thread.quit)
        self._scan_worker.failed.connect(self._scan_thread.quit)
        self._scan_thread.finished.connect(self._scan_worker.deleteLater)
        self._scan_thread.finished.connect(self._thread_finished)
        self._scan_thread.finished.connect(self._scan_thread.deleteLater)
        self._update_action_states()
        self._scan_thread.start()

    @Slot()
    def _thread_finished(self) -> None:
        self.scan_btn.setText("开始扫描")
        self.scan_btn.setObjectName("primaryButton")
        repolish(self.scan_btn)
        self._scan_thread = None
        self._scan_worker = None
        self._set_task_busy(False)

    @Slot(object)
    def on_progress(self, event: ScanProgress) -> None:
        if self._scan_stopping:
            return
        self.progress.setValue(event.percent)
        key = event.stage_key
        card = self.stage_cards[key]
        if not event.stage_done:
            if key not in self.stage_started:
                self.stage_started[key] = time.monotonic()
            card.set_state("active")
            if event.total > 0 and event.current > 0 and "断开连接" not in event.message:
                elapsed = time.monotonic() - self.stage_started[key]
                if elapsed >= 0.8:
                    ratio = min(1.0, event.current / event.total)
                    if ratio > 0:
                        self.stage_estimates[key] = max(
                            elapsed,
                            self.stage_estimates[key] * 0.3 + (elapsed / ratio) * 0.7,
                        )
        elif card.state != "done":
            start = self.stage_started.setdefault(key, time.monotonic())
            actual = max(0.0, time.monotonic() - start)
            self.stage_estimates[key] = max(0.1, actual)
            card.set_state("done")
            card.set_actual(actual, datetime.now())
        card.set_detail(event.message)
        self.status.setText(event.stage_name)
        self.status_meta.setText(event.message)
        self._recalculate_timeline()

    @Slot(object)
    def on_scan_done(self, result: ScanResult) -> None:
        if result.cancelled:
            for card in self.stage_cards.values():
                if card.state == "active":
                    card.set_state("skipped")
                    card.set_detail("扫描已由用户停止")
                    card.timing.setText("用户停止")
                elif card.state == "pending":
                    card.set_state("skipped")
                    card.timing.setText("未执行")
            self.status.setText("视频扫描已停止")
            self.status_meta.setText(
                f"已按请求停止 · 已处理 {result.images} 条视频 · 已保留已有待审核组与已完成抽帧缓存。"
            )
            self.total_eta.setText("已停止")
            self.scan_started_at = None
            self.refresh_stats()
            self.status_message.emit("视频去重扫描已停止")
            return

        self.progress.setValue(100)
        for card in self.stage_cards.values():
            if card.state == "active":
                card.set_state("done")
            elif card.state == "pending":
                card.set_state("skipped")
                card.timing.setText("本次扫描未执行")

        self.status.setText("视频扫描完成")
        summary = (
            f"{result.images} 条视频 · {result.candidate_pairs} 个候选对 · "
            f"{result.duplicate_groups} 组重复视频待审核"
        )
        if result.errors:
            summary += f" · 读取失败 {len(result.errors)} 条（详情见日志）"
        self.status_meta.setText(summary)
        self.total_eta.setText("已完成")
        self.scan_started_at = None
        self.refresh_stats()
        self.status_message.emit(f"视频扫描完成：{result.duplicate_groups} 组重复视频待审核")

    @Slot(str)
    def on_scan_failed(self, message: str) -> None:
        self.status.setText("视频扫描失败")
        self.status_meta.setText(message)
        self.total_eta.setText("扫描已中断")
        self.scan_started_at = None
        for card in self.stage_cards.values():
            if card.state == "active":
                card.set_state("failed")
                card.timing.setText("执行失败")
                break
        self.refresh_stats()
        self.status_message.emit(f"视频去重扫描失败：{message}")

    def open_reviewer(self) -> None:
        if self._scan_thread is not None or self.delete_thread is not None:
            return
        if not self.db.video_group_count():
            self.refresh_stats()
            return
        dialog = VideoReviewerDialog(self.db, self.settings, self.logger, self)
        dialog.compare_requested.connect(self.compare_requested)
        self._review_dialog = dialog
        try:
            dialog.exec()
        finally:
            self._review_dialog = None
            dialog.deleteLater()
        self.refresh_stats()

    def auto_delete(self) -> None:
        if self._scan_thread is not None or self.delete_thread is not None:
            return
        groups = self.db.video_group_count()
        if groups == 0:
            self.refresh_stats()
            return
        keep_lowest = self.settings.keep_lowest
        mode = "移入回收站" if self.settings.move_to_recycle_bin else "永久删除"
        confirm_btn_text = "自动移入回收站" if self.settings.move_to_recycle_bin else "自动永久删除"
        reclaim = format_bytes(self.db.video_reclaimable_bytes(keep_lowest=keep_lowest))
        title = "确认自动保留最小清晰度" if keep_lowest else "确认自动保留最高清晰度"
        target_desc = (
            "每组仅保留清晰度最低（分辨率 → 帧率 → 码率 → 文件体积最小）的一条，"
            if keep_lowest
            else "每组仅保留清晰度最高（分辨率 → 帧率 → 码率 → 文件体积）的一条，"
        )
        if not confirm_destructive(
            self,
            title,
            f"将处理剩余 {groups} 组重复视频：\n"
            f"{target_desc}"
            f"其余{mode}（预计释放 {reclaim}）。\n\n是否继续？",
            confirm_btn_text,
        ):
            return

        self._set_task_busy(True)
        self.scan_btn.setEnabled(False)
        self.progress.setValue(0)
        self.status.setText("正在自动清理重复视频")
        self.status_meta.setText(f"正在处理 {groups} 组…")
        self.total_eta.setText("清理进行中")

        thread = QThread(self)
        worker = VideoDeleteWorker(
            self.db,
            self.settings.move_to_recycle_bin,
            self.logger,
            keep_lowest=keep_lowest,
        )
        self.delete_thread = thread
        self.delete_worker = worker
        worker.moveToThread(thread)
        thread.started.connect(worker.run)
        worker.progress.connect(self._on_delete_progress)
        worker.done.connect(self._on_delete_done)
        worker.failed.connect(self._on_delete_failed)
        worker.done.connect(thread.quit)
        worker.failed.connect(thread.quit)
        thread.finished.connect(worker.deleteLater)
        thread.finished.connect(self._delete_thread_finished)
        thread.finished.connect(thread.deleteLater)
        thread.start()

    @Slot(int, int)
    def _on_delete_progress(self, done: int, total: int) -> None:
        self.progress.setValue(100 * done // max(1, total))
        self.status_meta.setText(f"已处理 {done}/{total} 组")

    @Slot(object)
    def _on_delete_done(self, stats: DeleteStats) -> None:
        self.refresh_stats()
        self.progress.setValue(100)
        self.total_eta.setText("清理已结束")
        self.status.setText("清理完成" if not stats.errors else "清理完成，部分记录待核查")
        text = f"已清理 {stats.count} 条重复视频 · 释放 {format_bytes(stats.bytes)}"
        if stats.errors:
            text += f" · {stats.errors} 项失败，相关组已保留"
        self.status_meta.setText(text)
        self.status_message.emit(text)

    @Slot(str)
    def _on_delete_failed(self, message: str) -> None:
        self.refresh_stats()
        self.status.setText("清理中断")
        self.status_meta.setText(message)
        self.total_eta.setText("清理已中断")

    @Slot()
    def _delete_thread_finished(self) -> None:
        self.delete_worker = None
        self.delete_thread = None
        self._set_task_busy(False)

    def refresh_stats(self) -> None:
        self._group_count = self.db.video_group_count()
        self._groups_number.setText(str(self._group_count))
        self._videos_number.setText(str(self.db.video_count_in_groups()))
        self._reclaim_label.setText(
            format_bytes(self.db.video_reclaimable_bytes(keep_lowest=self.settings.keep_lowest))
        )
        self._update_action_states()
        self.groups_changed.emit(self._group_count)

    def shutdown(self) -> bool:
        if self._review_dialog is not None:
            self._review_dialog.reject()
            if self._review_dialog is not None:
                return False
        if self._scan_thread is not None:
            self._request_scan_stop()
            loop = QEventLoop()
            self._scan_thread.finished.connect(loop.quit)
            loop.exec()
        if self.delete_thread is not None:
            loop = QEventLoop()
            self.delete_thread.finished.connect(loop.quit)
            loop.exec()
        return True
