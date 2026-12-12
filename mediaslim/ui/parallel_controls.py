"""Accessible, separately clickable stepper controls for spinboxes."""

from PySide6.QtWidgets import QSpinBox

from mediaslim.ui.components import StepperControl


def parallelism_controls(spinbox: QSpinBox, label: str = "最大并发数") -> StepperControl:
    """Keep vector step buttons outside the editable field and mirror disabled state."""
    return StepperControl(spinbox, label=label)
