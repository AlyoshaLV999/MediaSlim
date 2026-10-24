"""Accessible, separately clickable controls for a queue's concurrency limit."""

from PySide6.QtWidgets import QHBoxLayout, QSpinBox, QToolButton, QWidget


def parallelism_controls(spinbox: QSpinBox, label: str = "最大并发数") -> QWidget:
    """Keep step buttons outside the editable field so either arrow can be clicked."""
    container = QWidget()
    row = QHBoxLayout(container)
    row.setContentsMargins(0, 0, 0, 0)
    row.setSpacing(3)
    spinbox.setButtonSymbols(QSpinBox.ButtonSymbols.NoButtons)
    spinbox.setSuffix("")
    spinbox.setFixedWidth(52)
    row.addWidget(spinbox)
    for symbol, label, step, limit in (
        ("▲", f"增加{label}", spinbox.stepUp, spinbox.maximum),
        ("▼", f"减少{label}", spinbox.stepDown, spinbox.minimum),
    ):
        button = QToolButton(container)
        button.setText(symbol)
        button.setToolTip(label)
        button.setAccessibleName(label)
        button.setFixedSize(30, 32)
        button.clicked.connect(step)
        spinbox.valueChanged.connect(
            lambda value, control=button, boundary=limit: control.setEnabled(value != boundary())
        )
        button.setEnabled(spinbox.value() != limit())
        row.addWidget(button)
    return container
