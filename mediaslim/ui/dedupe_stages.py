"""Scan stage descriptions and compact timeline rows for image deduplication."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QFrame, QHBoxLayout, QLabel, QVBoxLayout, QWidget

from mediaslim.ui.theme import repolish, text_label


@dataclass(frozen=True, slots=True)
class StageSpec:
    key: str
    title: str
    description: str
    baseline_seconds: float


STAGE_SPECS = (
    StageSpec("discover", "索引图像", "遍历目录并识别支持的图像文件", 4.0),
    StageSpec("fingerprint", "计算指纹", "读取图像并计算 pHash 与颜色直方图", 20.0),
    StageSpec("persist", "保存索引", "把本次扫描元数据写入本地数据库", 4.0),
    StageSpec("candidate", "候选检索", "按宽高比、pHash、颜色及缩略图缩小比较范围", 10.0),
    StageSpec("verify", "严格验证", "执行 SSIM、MAE、边缘与局部变化校验", 45.0),
    StageSpec("group", "安全分组", "核对字节副本并对视觉重复执行两两安全分组", 3.0),
)


def format_duration(seconds: float) -> str:
    whole_seconds = max(0, round(seconds))
    if whole_seconds < 60:
        return f"{whole_seconds} 秒"
    minutes, seconds = divmod(whole_seconds, 60)
    if minutes < 60:
        return f"{minutes} 分 {seconds:02d} 秒"
    hours, minutes = divmod(minutes, 60)
    return f"{hours} 小时 {minutes:02d} 分"


def format_finish_time(value: datetime) -> str:
    now = datetime.now()
    if value.date() == now.date():
        return value.strftime("%H:%M:%S")
    return value.strftime("%m-%d %H:%M")


class ScanStepCard(QFrame):
    """Compact timeline card displaying a single dedupe scan stage."""

    def __init__(
        self, index: int, spec: StageSpec, parent: QWidget | None = None
    ) -> None:
        super().__init__(parent)
        self.index = index
        self.spec = spec
        self.state = "pending"
        self.setObjectName("stepCard")
        self.setProperty("state", self.state)

        layout = QHBoxLayout(self)
        layout.setContentsMargins(8, 6, 8, 6)
        layout.setSpacing(8)

        self.badge = QLabel(str(index + 1))
        self.badge.setObjectName("stepBadge")
        self.badge.setProperty("state", self.state)
        self.badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.badge.setAccessibleName("待执行")
        layout.addWidget(self.badge, 0, Qt.AlignmentFlag.AlignTop)

        text_layout = QVBoxLayout()
        text_layout.setContentsMargins(0, 0, 0, 0)
        text_layout.setSpacing(2)

        self.title = QLabel(spec.title)
        self.title.setObjectName("stepTitle")
        text_layout.addWidget(self.title)

        self.detail = text_label(spec.description, "stepDetail", wrap=True)
        text_layout.addWidget(self.detail)
        layout.addLayout(text_layout, 1)

        self.timing = QLabel()
        self.timing.setObjectName("stepTiming")
        self.timing.setAlignment(
            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
        )
        self.timing.setMinimumWidth(90)
        layout.addWidget(self.timing)

    def set_state(self, state: str) -> None:
        if self.state == state:
            return
        self.state = state
        self.setProperty("state", state)
        self.badge.setProperty("state", state)
        symbols = {
            "pending": str(self.index + 1),
            "active": "●",
            "done": "✓",
            "failed": "!",
            "skipped": "–",
        }
        self.badge.setText(symbols.get(state, str(self.index + 1)))
        self.badge.setAccessibleName(
            {
                "pending": "待执行",
                "active": "进行中",
                "done": "已完成",
                "failed": "失败",
                "skipped": "已跳过",
            }.get(state, state)
        )
        repolish(self)
        repolish(self.badge)

    def set_detail(self, text: str) -> None:
        self.detail.setText(text or self.spec.description)

    def set_estimate(self, estimated_seconds: float, finish_at: datetime) -> None:
        self.timing.setText(
            f"预计用时 {format_duration(estimated_seconds)}\n"
            f"预计完成 {format_finish_time(finish_at)}"
        )

    def set_actual(self, seconds: float, finished_at: datetime) -> None:
        self.timing.setText(
            f"实际用时 {format_duration(seconds)}\n"
            f"完成于 {format_finish_time(finished_at)}"
        )

    def reset(self) -> None:
        self.set_state("pending")
        self.set_detail(self.spec.description)
        self.timing.clear()
