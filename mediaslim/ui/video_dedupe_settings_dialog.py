"""Edit the duplicate-video scanner's multi-frame matching parameters."""

from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QDoubleSpinBox,
    QFormLayout,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from mediaslim.dedupe.video_config import VideoDedupeSettings
from mediaslim.ui.components import PageHeader, SurfaceCard
from mediaslim.ui.theme import page_scroll, text_label


class VideoDedupeSettingsDialog(QDialog):
    """Stage edits until the user saves or cancels video dedupe parameters."""

    def __init__(
        self,
        settings: VideoDedupeSettings,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.settings = settings
        self.controls: dict[str, QSpinBox | QDoubleSpinBox | QComboBox] = {}
        self.setWindowTitle("MediaSlim · 视频去重高级参数")
        self.resize(580, 660)
        self.setMinimumSize(480, 420)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(20, 16, 20, 16)
        outer.setSpacing(12)
        outer.addWidget(
            PageHeader(
                "视频去重对比参数",
                "保存后的参数会用于下一次视频去重扫描。",
                compact=True,
            )
        )

        content = QWidget()
        content.setObjectName("page")
        body = QVBoxLayout(content)
        body.setContentsMargins(0, 0, 4, 0)
        body.setSpacing(12)

        form = self._section(body, "并发与候选筛选")
        self._combo(
            form,
            "keep_mode",
            "自动保留清晰度策略",
            (
                ("highest", "保留最高清晰度（画质优先）"),
                ("lowest", "保留最小清晰度（省空间优先）"),
            ),
        )
        self._integer(form, "fingerprint_workers", "抽帧解码线程数", 1, 32)
        self._combo(
            form,
            "io_mode",
            "磁盘 I/O 模式",
            (
                ("auto", "自动检测（推荐）"),
                ("hdd", "机械硬盘 / USB 保护模式"),
                ("ssd", "固态硬盘并发模式"),
            ),
        )
        self._integer(form, "prefetch_buffer_mb", "顺序预读缓存上限", 32, 2048, " MB")
        self._integer(form, "disconnect_wait_seconds", "掉盘等待重连超时", 0, 600, " 秒")
        self._decimal(form, "duration_tol_seconds", "时长绝对容差", 0.0, 60.0, 0.5, 1, " 秒")
        self._decimal(form, "duration_tol_ratio", "时长比例容差", 0.0, 0.25, 0.005, 3)
        self._decimal(form, "aspect_ratio_rel_tol", "宽高比相对容差", 0.0, 0.25, 0.005, 3)

        form = self._section(body, "多帧感知哈希与严格校验")
        self._integer(form, "frame_phash_max_dist", "单帧 pHash 最大距离", 0, 32)
        self._decimal(form, "median_phash_max_dist", "中位 pHash 最大距离", 0.0, 32.0, 0.5, 1)
        self._integer(form, "min_matched_frames", "最少匹配帧数", 2, 8)
        self._decimal(form, "min_match_ratio", "最低匹配帧比例", 0.25, 1.0, 0.05, 2)
        self._decimal(form, "min_hist_corr", "颜色直方图相关性下限", -1.0, 1.0, 0.02, 2)
        self._decimal(form, "max_thumb_mae", "缩略图 MAE 上限", 1.0, 64.0, 1.0, 1)
        self._decimal(form, "min_thumb_ssim", "缩略图 SSIM 下限", 0.40, 1.0, 0.02, 2)

        outer.addWidget(page_scroll(content), 1)
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.RestoreDefaults
            | QDialogButtonBox.StandardButton.Save
            | QDialogButtonBox.StandardButton.Cancel
        )
        restore = buttons.button(QDialogButtonBox.StandardButton.RestoreDefaults)
        restore.setText("恢复默认")
        restore.clicked.connect(self.restore_defaults)
        save = buttons.button(QDialogButtonBox.StandardButton.Save)
        save.setText("保存")
        save.setObjectName("primaryButton")
        cancel = buttons.button(QDialogButtonBox.StandardButton.Cancel)
        cancel.setText("取消")
        for btn in buttons.buttons():
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        outer.addWidget(buttons)

    @staticmethod
    def _section(body: QVBoxLayout, name: str) -> QFormLayout:
        card = SurfaceCard(name, margins=(14, 12, 14, 12), spacing=8)
        form = QFormLayout()
        form.setHorizontalSpacing(16)
        form.setVerticalSpacing(6)
        form.setLabelAlignment(Qt.AlignmentFlag.AlignLeft)
        form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.FieldsStayAtSizeHint)
        card.body_layout.addLayout(form)
        body.addWidget(card)
        return form

    def _add(
        self,
        form: QFormLayout,
        key: str,
        label: str,
        widget: QSpinBox | QDoubleSpinBox | QComboBox,
    ) -> None:
        widget.setAccessibleName(label)
        widget.setMinimumWidth(116)
        field_label = text_label(label)
        field_label.setBuddy(widget)
        self.controls[key] = widget
        form.addRow(field_label, widget)

    def _combo(
        self,
        form: QFormLayout,
        key: str,
        label: str,
        choices: tuple[tuple[str, str], ...],
    ) -> None:
        widget = QComboBox()
        for value, text in choices:
            widget.addItem(text, value)
        current = str(getattr(self.settings, key))
        index = widget.findData(current)
        if index >= 0:
            widget.setCurrentIndex(index)
        self._add(form, key, label, widget)

    def _integer(
        self,
        form: QFormLayout,
        key: str,
        label: str,
        low: int,
        high: int,
        suffix: str = "",
    ) -> None:
        widget = QSpinBox()
        widget.setRange(low, high)
        widget.setSuffix(suffix)
        widget.setValue(int(getattr(self.settings, key)))
        self._add(form, key, label, widget)

    def _decimal(
        self,
        form: QFormLayout,
        key: str,
        label: str,
        low: float,
        high: float,
        step: float,
        decimals: int = 3,
        suffix: str = "",
    ) -> None:
        widget = QDoubleSpinBox()
        widget.setRange(low, high)
        widget.setDecimals(decimals)
        widget.setSingleStep(step)
        widget.setSuffix(suffix)
        widget.setValue(float(getattr(self.settings, key)))
        self._add(form, key, label, widget)

    def restore_defaults(self) -> None:
        """Reset all controls to machine-appropriate default values."""
        defaults = VideoDedupeSettings.default_for_machine()
        for key, widget in self.controls.items():
            value = getattr(defaults, key)
            if isinstance(widget, QComboBox):
                idx = widget.findData(value)
                if idx >= 0:
                    widget.setCurrentIndex(idx)
            else:
                widget.setValue(value)

    def apply(self) -> None:
        """Apply edited fields to the settings instance."""
        for key, widget in self.controls.items():
            if isinstance(widget, QComboBox):
                setattr(self.settings, key, widget.currentData())
            else:
                setattr(self.settings, key, widget.value())
