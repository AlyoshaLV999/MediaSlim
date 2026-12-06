"""Edit the duplicate-image scanner's tuning parameters."""

from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QDoubleSpinBox,
    QFormLayout,
    QFrame,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from mediaslim.dedupe.config import DedupeSettings
from mediaslim.ui.theme import page_scroll, text_label


class DedupeSettingsDialog(QDialog):
    """Stage edits until the caller accepts and saves the dedupe settings."""

    def __init__(self, settings: DedupeSettings, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.settings = settings
        self.controls: dict[str, QSpinBox | QDoubleSpinBox] = {}
        self.setWindowTitle("MediaSlim · 图像去重高级参数")
        self.resize(594, 648)
        self.setMinimumSize(490, 390)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(20, 16, 20, 16)
        outer.setSpacing(12)
        outer.addWidget(text_label("图像去重高级对比参数", "pageTitle"))
        outer.addWidget(
            text_label("保存后的参数会用于下一次重复图像扫描。", "muted", wrap=True)
        )

        content = QWidget()
        content.setObjectName("page")
        body = QVBoxLayout(content)
        body.setContentsMargins(0, 0, 4, 0)
        body.setSpacing(12)

        form = self._section(body, "并发与候选")
        self._integer(form, "fingerprint_workers", "指纹线程", 1, 64)
        self._integer(form, "compare_workers", "验证线程", 1, 64)
        self._integer(form, "candidate_phash_distance", "候选 pHash 距离", 0, 32)
        self._decimal(
            form, "candidate_hist_corr_min", "候选直方图相关性下限", -1, 1, 0.01
        )
        self._decimal(form, "aspect_ratio_rel_tol", "宽高比相对容差", 0, 0.20, 0.002)

        form = self._section(body, "严格验证")
        self._integer(form, "verify_max_side", "验证最大边", 256, 4096, " px")
        self._decimal(form, "final_ssim_min", "SSIM 下限", 0.90, 1, 0.0005, 5)
        self._decimal(form, "final_mae_max", "MAE 上限", 0, 30, 0.1, 3)
        self._decimal(form, "edge_mismatch_max", "边缘不匹配上限", 0, 0.5, 0.002)
        self._decimal(form, "edge_tolerance_px", "边缘容差", 0, 5, 0.1, 2, " px")
        self._integer(form, "local_diff_pixel_threshold", "局部像素差阈值", 1, 80)
        self._integer(form, "local_window", "局部检测窗口", 5, 128, " px")
        self._decimal(form, "local_change_frac_max", "局部变化比例上限", 0, 1, 0.005)

        outer.addWidget(page_scroll(content), 1)
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Save
            | QDialogButtonBox.StandardButton.Cancel
        )
        save = buttons.button(QDialogButtonBox.StandardButton.Save)
        save.setText("保存")
        save.setObjectName("primaryButton")
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setText("取消")
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        outer.addWidget(buttons)

    @staticmethod
    def _section(body: QVBoxLayout, name: str) -> QFormLayout:
        panel = QFrame()
        panel.setObjectName("panel")
        form = QFormLayout(panel)
        form.setContentsMargins(14, 12, 14, 12)
        form.setHorizontalSpacing(16)
        form.setVerticalSpacing(6)
        form.setLabelAlignment(Qt.AlignmentFlag.AlignLeft)
        form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.FieldsStayAtSizeHint)
        form.addRow(text_label(name, "sectionTitle"))
        body.addWidget(panel)
        return form

    def _add(
        self, form: QFormLayout, key: str, label: str, widget: QSpinBox | QDoubleSpinBox
    ) -> None:
        widget.setAccessibleName(label)
        widget.setMinimumWidth(116)
        field_label = text_label(label)
        field_label.setBuddy(widget)
        self.controls[key] = widget
        form.addRow(field_label, widget)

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
        decimals: int = 4,
        suffix: str = "",
    ) -> None:
        widget = QDoubleSpinBox()
        widget.setRange(low, high)
        widget.setDecimals(decimals)
        widget.setSingleStep(step)
        widget.setSuffix(suffix)
        widget.setValue(float(getattr(self.settings, key)))
        self._add(form, key, label, widget)

    def apply(self) -> None:
        """Transfer the accepted form values to the caller's settings draft."""
        for key, widget in self.controls.items():
            setattr(self.settings, key, widget.value())
