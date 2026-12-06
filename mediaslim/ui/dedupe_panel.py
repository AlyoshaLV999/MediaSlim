"""Integrated duplicate-image scan and review pages (ported from PicMatch)."""

from __future__ import annotations

import logging
import time
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path

from PySide6.QtCore import QEventLoop, QObject, QSignalBlocker, QSize, Qt, QThread, Signal, Slot
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QProgressBar,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from mediaslim.db.database import Database
from mediaslim.dedupe.config import DedupeSettings
from mediaslim.dedupe.deletion import DeleteStats
from mediaslim.dedupe.scanner import Scanner, ScanProgress, ScanResult
from mediaslim.dedupe.workers import DeleteWorker, ScanWorker
from mediaslim.ui.dedupe_reviewer import ReviewerDialog, format_bytes
from mediaslim.ui.dedupe_settings_dialog import DedupeSettingsDialog
from mediaslim.ui.dedupe_stages import STAGE_SPECS, ScanStepCard, format_finish_time
from mediaslim.ui.theme import glyph, page_scroll, repolish, text_button, text_label


def _panel(title: str, role: str = "panel") -> tuple[QFrame, QVBoxLayout]:
    panel = QFrame()
    panel.setObjectName(role)
    layout = QVBoxLayout(panel)
    layout.setContentsMargins(16, 14, 16, 14)
    layout.setSpacing(8)
    layout.addWidget(text_label(title, "sectionTitle"))
    return panel, layout


class DedupeWorkspace(QObject):
    """Coordinate duplicate-image scanning, manual review, and auto-deduplication."""

    status_message = Signal(str)
    settings_changed = Signal()
    groups_changed = Signal(int)
    jump_to_review = Signal()
    jump_to_scan = Signal()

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
        self.parent_widget = parent
        self.scanner = Scanner(self.db, self.settings, self.logger)
        self._scan_thread: QThread | None = None
        self._scan_worker: ScanWorker | None = None
        self.delete_thread: QThread | None = None
        self.delete_worker: DeleteWorker | None = None
        self._review_dialog: ReviewerDialog | None = None
        self._scan_stopping = False
        self._task_busy = False
        self._group_count = 0

        self.stage_cards: dict[str, ScanStepCard] = {}
        self.stage_estimates = {spec.key: spec.baseline_seconds for spec in STAGE_SPECS}
        self.stage_started: dict[str, float] = {}
        self.stage_actual: dict[str, float] = {}
        self.current_stage_index: int | None = None
        self.scan_started_at: float | None = None

        self.scan_page = self._build_scan_wrapper()
        self.review_page = page_scroll(self._build_review_page())
        self._update_folder_count()
        self._update_review_mode()
        self.refresh_stats()

    def _build_scan_wrapper(self) -> QWidget:
        wrapper = QWidget()
        outer = QVBoxLayout(wrapper)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        outer.addWidget(page_scroll(self._build_scan_page()), 1)
        outer.addWidget(self._build_task_panel())
        return wrapper

    def _build_scan_page(self) -> QWidget:
        page = QWidget()
        page.setObjectName("page")
        layout = QVBoxLayout(page)
        layout.setContentsMargins(20, 16, 20, 16)
        layout.setSpacing(14)

        header = QHBoxLayout()
        labels = QVBoxLayout()
        labels.setSpacing(2)
        labels.addWidget(text_label("重复图像扫描", "pageTitle"))
        labels.addWidget(
            text_label("选择要检查的文件夹，查找完全副本和视觉重复。", "muted", wrap=True)
        )
        header.addLayout(labels, 1)
        self.scan_btn = text_button("开始扫描", "primaryButton")
        self.scan_btn.clicked.connect(self.start_scan)
        header.addWidget(self.scan_btn, 0, Qt.AlignmentFlag.AlignTop)
        layout.addLayout(header)

        content = QHBoxLayout()
        content.setSpacing(14)
        layout.addLayout(content, 1)

        sources, source_layout = _panel("扫描目录")
        self.folder_count = text_label("0 个目录", "muted")
        source_layout.addWidget(self.folder_count)

        controls = QHBoxLayout()
        controls.setSpacing(8)
        add_btn = text_button("添加文件夹", icon_name="add")
        self._remove_btn = text_button("移除")
        self._clear_btn = text_button("清空")
        self._remove_btn.setToolTip("从扫描列表移除选中的目录")
        self._clear_btn.setToolTip("清空扫描目录列表")
        for action in (add_btn, self._remove_btn, self._clear_btn):
            controls.addWidget(action)
        controls.addStretch(1)
        source_layout.addLayout(controls)

        self._folders = QStackedWidget()
        self.folder_list = QListWidget()
        self.folder_list.setAccessibleName("扫描目录")
        self.folder_list.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.folder_list.setTextElideMode(Qt.TextElideMode.ElideMiddle)
        self.folder_list.setUniformItemSizes(True)
        self.folder_list.itemSelectionChanged.connect(self._update_action_states)
        self._folders.addWidget(self.folder_list)

        empty = QFrame()
        empty.setObjectName("emptyFolders")
        empty_layout = QVBoxLayout(empty)
        empty_layout.setContentsMargins(16, 16, 16, 16)
        empty_layout.setSpacing(8)
        empty_layout.setAlignment(Qt.AlignmentFlag.AlignCenter)
        folder_icon = QLabel()
        folder_icon.setPixmap(glyph("folder").pixmap(QSize(32, 32)))
        empty_layout.addWidget(folder_icon, 0, Qt.AlignmentFlag.AlignHCenter)
        empty_layout.addWidget(text_label("尚未添加目录", "sectionTitle"), 0, Qt.AlignmentFlag.AlignHCenter)
        hint = text_label("添加一个或多个文件夹开始扫描。", "muted", wrap=True)
        hint.setAlignment(Qt.AlignmentFlag.AlignCenter)
        empty_layout.addWidget(hint)
        self._folders.addWidget(empty)
        self._folders.setMinimumHeight(140)
        source_layout.addWidget(self._folders, 1)

        self.subfolders = QCheckBox("扫描子文件夹")
        self.subfolders.setChecked(self.settings.include_subfolders)
        source_layout.addWidget(self.subfolders)
        add_btn.clicked.connect(self.add_folder)
        self._remove_btn.clicked.connect(self.remove_folder)
        self._clear_btn.clicked.connect(self.clear_folders)
        self.subfolders.toggled.connect(self._subfolders_changed)

        stages, stages_layout = _panel("扫描阶段")
        for index, spec in enumerate(STAGE_SPECS):
            step = ScanStepCard(index, spec)
            self.stage_cards[spec.key] = step
            stages_layout.addWidget(step)
        stages_layout.addStretch(1)
        content.addWidget(sources, 1)
        content.addWidget(stages, 2)
        self._scan_controls = (add_btn, self.folder_list, self.subfolders)
        return page

    def _build_review_page(self) -> QWidget:
        page = QWidget()
        page.setObjectName("page")
        layout = QVBoxLayout(page)
        layout.setContentsMargins(20, 16, 20, 16)
        layout.setSpacing(14)

        labels = QVBoxLayout()
        labels.setSpacing(2)
        labels.addWidget(text_label("去重审核", "pageTitle"))
        labels.addWidget(
            text_label("核对扫描结果，再决定每组要保留的图像。", "muted", wrap=True)
        )
        layout.addLayout(labels)

        panel, summary = _panel("待处理结果")
        metrics = QHBoxLayout()
        metrics.setSpacing(12)
        self._groups_number = text_label("0", "metric")
        self._images_number = text_label("0", "metric")
        for caption, value in (
            ("重复组", self._groups_number),
            ("组内图像", self._images_number),
        ):
            metric, metric_layout = _panel(caption, "metricPanel")
            value.setAccessibleName(caption)
            metric_layout.insertWidget(0, value)
            metrics.addWidget(metric, 1)
        summary.addLayout(metrics)

        self._review_status = text_label("", "muted", wrap=True)
        summary.addWidget(self._review_status)
        self._review_mode = text_label("", "muted", wrap=True)
        summary.addWidget(self._review_mode)

        self._delete_progress_label = text_label("", "notice", wrap=True)
        self._delete_progress_label.hide()
        summary.addWidget(self._delete_progress_label)

        actions = QHBoxLayout()
        actions.setSpacing(8)
        self.review_btn = text_button("人工审核", "primaryButton")
        self.delete_btn = text_button("自动删重…", "dangerButton")
        scan_page_btn = text_button("前往扫描")
        for action in (self.review_btn, self.delete_btn, scan_page_btn):
            actions.addWidget(action)
        actions.addStretch(1)
        summary.addLayout(actions)
        layout.addWidget(panel)
        layout.addStretch(1)

        self.review_btn.clicked.connect(self.open_reviewer)
        self.delete_btn.clicked.connect(self.auto_delete)
        scan_page_btn.clicked.connect(self.jump_to_scan.emit)
        return page

    def _build_task_panel(self) -> QFrame:
        panel = QFrame()
        panel.setObjectName("taskPanel")
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(20, 12, 20, 12)
        layout.setSpacing(6)
        topline = QHBoxLayout()
        self.status = text_label("就绪", "statusMain")
        self.total_eta = text_label("", "muted")
        topline.addWidget(self.status)
        topline.addStretch(1)
        topline.addWidget(self.total_eta)
        self._review_jump = text_button("查看待审核")
        self._review_jump.clicked.connect(self.jump_to_review.emit)
        topline.addWidget(self._review_jump)
        self._review_jump.hide()
        layout.addLayout(topline)
        self.progress = QProgressBar()
        self.progress.setObjectName("thinProgress")
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        self.progress.setAccessibleName("当前扫描进度")
        self.progress.setTextVisible(False)
        layout.addWidget(self.progress)
        self.status_meta = text_label("添加扫描目录后即可开始。", "statusMeta", wrap=True)
        layout.addWidget(self.status_meta)
        return panel

    def set_move_to_recycle_bin(self, enabled: bool) -> None:
        self.settings.move_to_recycle_bin = enabled
        self._update_review_mode()

    def _subfolders_changed(self, checked: bool) -> None:
        self.settings.include_subfolders = checked
        self.settings_changed.emit()

    def _update_review_mode(self) -> None:
        recycle = self.settings.move_to_recycle_bin
        self._review_mode.setText(
            f"删除方式：{'移入回收站' if recycle else '永久删除'}。"
            "自动删重会保留每组文件体积最大的一张。"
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
        self.delete_btn.setEnabled(idle and self._group_count > 0)
        self._review_jump.setVisible(idle and self._group_count > 0)

    def _update_folder_count(self) -> None:
        count = self.folder_list.count()
        self.folder_count.setText(f"{count} 个目录")
        self._folders.setCurrentIndex(0 if count else 1)
        self._update_action_states()

    def add_folder(self) -> None:
        folder = QFileDialog.getExistingDirectory(self.parent_widget, "选择图像文件夹")
        if not folder:
            return
        existing = {
            self.folder_list.item(i).text() for i in range(self.folder_list.count())
        }
        if folder not in existing:
            item = QListWidgetItem(folder)
            item.setToolTip(folder)
            self.folder_list.addItem(item)
            self._update_folder_count()
            self.logger.info("Dedupe folder added: %s", folder)

    def remove_folder(self) -> None:
        for item in self.folder_list.selectedItems():
            self.folder_list.takeItem(self.folder_list.row(item))
        self._update_folder_count()

    def clear_folders(self) -> None:
        self.folder_list.clear()
        self._update_folder_count()

    def open_settings_dialog(self) -> bool:
        """Open the advanced dedupe parameters modal and return True if saved."""
        if self._task_busy:
            self.status_message.emit("扫描或删重进行中，暂时不能修改高级对比参数")
            return False
        draft = replace(self.settings)
        dialog = DedupeSettingsDialog(draft, self.parent_widget)
        try:
            if dialog.exec():
                dialog.apply()
                self.settings = draft
                self.scanner.settings = draft
                with QSignalBlocker(self.subfolders):
                    self.subfolders.setChecked(draft.include_subfolders)
                self._update_review_mode()
                self.settings_changed.emit()
                return True
        finally:
            dialog.deleteLater()
        return False

    def _reset_scan_timeline(self) -> None:
        self.stage_estimates = {spec.key: spec.baseline_seconds for spec in STAGE_SPECS}
        self.stage_started.clear()
        self.stage_actual.clear()
        self.current_stage_index = None
        self.scan_started_at = time.monotonic()
        for card in self.stage_cards.values():
            card.reset()
        self._recalculate_timeline()

    def _activate_stage(self, event: ScanProgress) -> None:
        key = event.stage_key
        card = self.stage_cards[key]
        if key not in self.stage_started:
            self.stage_started[key] = time.monotonic()
        card.set_state("active")
        self.current_stage_index = event.stage_index

    def _finish_stage(self, event: ScanProgress) -> None:
        key = event.stage_key
        start = self.stage_started.setdefault(key, time.monotonic())
        actual = max(0.0, time.monotonic() - start)
        self.stage_actual[key] = actual
        self.stage_estimates[key] = max(0.1, actual)
        card = self.stage_cards[key]
        card.set_state("done")
        card.set_actual(actual, datetime.now())

    def _update_workload_estimates(self, event: ScanProgress) -> None:
        if event.stage_key == "fingerprint" and event.current == 0 and event.total > 0:
            image_count = event.total
            fp_workers = max(1, min(self.settings.fingerprint_workers, 8))
            self.stage_estimates["fingerprint"] = max(3.0, image_count * 0.22 / fp_workers)
            self.stage_estimates["persist"] = max(1.5, image_count * 0.006)
            self.stage_estimates["candidate"] = max(2.0, image_count * 0.0035)
            self.stage_estimates["group"] = max(1.0, image_count * 0.001)
        if event.stage_key == "verify" and event.total > 0:
            compare_workers = max(1, min(self.settings.compare_workers, 12))
            workload_estimate = max(1.5, event.total * 0.35 / compare_workers)
            if "verify" not in self.stage_started:
                self.stage_estimates["verify"] = workload_estimate
            else:
                self.stage_estimates["verify"] = max(
                    self.stage_estimates["verify"], workload_estimate
                )

    def _update_dynamic_estimate(self, event: ScanProgress) -> None:
        if event.stage_done or event.total <= 0 or event.current <= 0:
            return
        start = self.stage_started.get(event.stage_key)
        if start is None:
            return
        elapsed = time.monotonic() - start
        ratio = min(1.0, event.current / event.total)
        if elapsed < 0.8 or ratio <= 0.0:
            return
        raw_total = elapsed / ratio
        previous = self.stage_estimates[event.stage_key]
        self.stage_estimates[event.stage_key] = max(elapsed, previous * 0.30 + raw_total * 0.70)

    def _recalculate_timeline(self) -> None:
        now_wall = datetime.now()
        now_mono = time.monotonic()
        finish_cursor = now_wall
        for spec in STAGE_SPECS:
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
        self.status_meta.setText("正在等待当前图像任务安全结束…")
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
        self.status.setText("正在启动扫描")
        self.status_meta.setText("正在准备扫描线程并建立初始时间估算…")
        self._reset_scan_timeline()

        self._scan_thread = QThread(self)
        self._scan_worker = ScanWorker(self.scanner, folders)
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
        self._update_workload_estimates(event)
        if not event.stage_done:
            self._activate_stage(event)
            self._update_dynamic_estimate(event)
        elif self.stage_cards[event.stage_key].state != "done":
            self._finish_stage(event)
        card = self.stage_cards[event.stage_key]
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
            self.status.setText("扫描已停止")
            self.status_meta.setText(
                f"已按请求停止 · 已处理 {result.images} 张图像 · "
                f"已验证 {result.verified_pairs} 个候选对；"
                "已保留原有待审核分组及本次已完成的指纹。"
            )
            self.total_eta.setText("已停止")
            self.scan_started_at = None
            self.refresh_stats()
            self.status_message.emit("图像去重扫描已停止")
            return

        self.progress.setValue(100)
        for card in self.stage_cards.values():
            if card.state == "active":
                card.set_state("done")
            elif card.state == "pending":
                card.set_state("skipped")
                card.timing.setText("本次扫描未执行")

        self.status.setText("扫描完成")
        summary = (
            f"{result.images} 张图像 · {result.candidate_pairs} 个候选对 · "
            f"{result.verified_pairs} 个严格验证 · {result.duplicate_groups} 组待审核"
        )
        if result.errors:
            summary += f" · 读取/对比错误 {len(result.errors)} 项（详情见日志）"
        self.status_meta.setText(summary)
        self.total_eta.setText("已完成")
        self.scan_started_at = None
        self.refresh_stats()
        self.status_message.emit(f"扫描完成：{result.duplicate_groups} 组重复图像待审核")

    @Slot(str)
    def on_scan_failed(self, message: str) -> None:
        self.status.setText("扫描失败")
        self.status_meta.setText(message)
        self.total_eta.setText("扫描已中断")
        self.scan_started_at = None
        for card in self.stage_cards.values():
            if card.state == "active":
                card.set_state("failed")
                card.timing.setText("执行失败")
                break
        self.refresh_stats()
        self.status_message.emit(f"图像去重扫描失败：{message}")

    def open_reviewer(self) -> None:
        if self._scan_thread is not None or self.delete_thread is not None:
            return
        if not self.db.group_count():
            self.refresh_stats()
            return
        dialog = ReviewerDialog(
            self.db, self.settings, self.logger, self.parent_widget
        )
        self._review_dialog = dialog
        previous_groups = self._group_count
        try:
            dialog.exec()
        finally:
            self._review_dialog = None
            dialog.deleteLater()
        self.refresh_stats()
        if previous_groups != self._group_count:
            self.status.setText("人工审核已更新")
            self.status_meta.setText(f"剩余 {self._group_count} 组待审核。")
            self.status_message.emit(f"人工审核已更新，剩余 {self._group_count} 组待审核")

    def auto_delete(self) -> None:
        if self._scan_thread is not None or self.delete_thread is not None:
            return
        groups = self.db.group_count()
        if groups == 0:
            self.refresh_stats()
            return
        mode = "移入回收站" if self.settings.move_to_recycle_bin else "永久删除"
        answer = QMessageBox.question(
            self.parent_widget,
            "确认自动删重",
            f"将处理剩余 {groups} 组："
            "每组仅保留“文件体积最大”的一张，"
            f"其余{mode}。\n"
            "建议重要素材先使用人工审核器。\n\n"
            "是否继续？",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return

        self._set_task_busy(True)
        self.scan_btn.setEnabled(False)
        self.progress.setValue(0)
        self.status.setText("正在执行删重")
        self.status_meta.setText(f"正在启动，待处理 {groups} 组")
        self.total_eta.setText("删重进行中")
        self._delete_progress_label.setText(f"正在自动删重（0/{groups} 组）…")
        self._delete_progress_label.setProperty("error", False)
        self._delete_progress_label.show()
        repolish(self._delete_progress_label)

        thread = QThread(self)
        worker = DeleteWorker(self.db, self.settings.move_to_recycle_bin, self.logger)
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
        self.status_meta.setText(f"已检查 {done}/{total} 组")
        self._delete_progress_label.setText(f"正在自动删重：{done}/{total} 组")

    @Slot(object)
    def _on_delete_done(self, stats: DeleteStats) -> None:
        self.refresh_stats()
        self.progress.setValue(100)
        self.total_eta.setText("删重已结束")
        self.status.setText("删重完成" if not stats.errors else "删重完成，部分记录待核查")
        text = f"已删除 {stats.count} 张 · {format_bytes(stats.bytes)}"
        if stats.errors:
            text += f" · {stats.errors} 项未处理，相关分组已保留，请在设置中查看日志"
        self.status_meta.setText(text)
        self._delete_progress_label.setProperty("error", bool(stats.errors))
        self._delete_progress_label.setText(text)
        repolish(self._delete_progress_label)
        self.status_message.emit(f"自动删重完成：{text}")

    @Slot(str)
    def _on_delete_failed(self, message: str) -> None:
        self.refresh_stats()
        self.status.setText("删重中断")
        self.status_meta.setText(f"{message} · 请在设置中查看日志")
        self.total_eta.setText("删重已中断")
        self._delete_progress_label.setProperty("error", True)
        self._delete_progress_label.setText(f"删重中断：{message}")
        repolish(self._delete_progress_label)

    @Slot()
    def _delete_thread_finished(self) -> None:
        self.delete_worker = None
        self.delete_thread = None
        self._set_task_busy(False)

    def refresh_stats(self) -> None:
        self._group_count = self.db.group_count()
        self._groups_number.setText(str(self._group_count))
        self._images_number.setText(str(self.db.image_count_in_groups()))
        self._review_status.setText(
            "可逐组查看原图和保留项。"
            if self._group_count
            else "暂无待审核结果。扫描完成后，重复组会显示在这里。"
        )
        self._update_action_states()
        self.groups_changed.emit(self._group_count)

    def is_busy(self) -> bool:
        return bool(
            self._scan_thread is not None
            or self.delete_thread is not None
            or self._review_dialog is not None
        )

    def shutdown(self) -> bool:
        """Stop any running scan/review/delete task cleanly before closing."""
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
