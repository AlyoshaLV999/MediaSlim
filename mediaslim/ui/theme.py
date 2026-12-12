"""Dual-appearance (Light & Dark) MediaSlim visual tokens, QSS, and crisp vector icons."""

from __future__ import annotations

import atexit
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
import tempfile
import weakref

from PySide6.QtCore import QEvent, QObject, QPointF, QRectF, QSize, Qt, Signal
from PySide6.QtGui import (
    QColor,
    QFont,
    QIcon,
    QPainter,
    QPainterPath,
    QPalette,
    QPen,
    QPixmap,
)
from PySide6.QtWidgets import (
    QAbstractButton,
    QApplication,
    QFrame,
    QLabel,
    QPushButton,
    QScrollArea,
    QWidget,
)


@dataclass(frozen=True, slots=True)
class ThemePalette:
    """Semantic color tokens verified for WCAG 2.1 AA contrast in Light and Dark."""

    scheme: str
    bg_grouped: str
    surface: str
    surface_subtle: str
    sidebar_bg: str
    sidebar_active: str
    sidebar_active_text: str
    label: str
    label_secondary: str
    accent_fill: str
    accent_hover: str
    accent_text: str
    danger_text: str
    danger_tint: str
    success_text: str
    warning_text: str
    disabled_text: str
    disabled_bg: str
    border_control: str
    step_active_border: str
    progress_chunk: str
    badge_bg: str
    badge_text: str
    focus_ring: str
    media_stage: str
    # Derived supporting tokens
    line: str
    hover_bg: str
    pressed_bg: str
    sidebar_hover: str
    sidebar_pressed: str
    card_selected_bg: str
    table_grid: str
    table_alt_row: str
    progress_bg: str
    groove_bg: str
    tooltip_bg: str
    tooltip_text: str
    primary_focus_border: str
    danger_border: str
    danger_hover_bg: str
    danger_pressed_bg: str
    accent_pressed: str


LIGHT_PALETTE = ThemePalette(
    scheme="light",
    bg_grouped="#f5f5f7",
    surface="#ffffff",
    surface_subtle="#eef2f1",
    sidebar_bg="#ebefee",
    sidebar_active="#d6ebe7",
    sidebar_active_text="#0a5c50",
    label="#1d1d1f",
    label_secondary="#51565c",
    accent_fill="#0d7365",
    accent_hover="#095c50",
    accent_text="#0c6b5e",
    danger_text="#c42b3b",
    danger_tint="#fdecee",
    success_text="#1c6e3d",
    warning_text="#8f5200",
    disabled_text="#5f696e",
    disabled_bg="#eef0f2",
    border_control="#768287",
    step_active_border="#3c7e70",
    progress_chunk="#8fd2bf",
    badge_bg="#eef2f1",
    badge_text="#1d1d1f",
    focus_ring="#0c6b5e",
    media_stage="#121619",
    line="#d2d9dc",
    hover_bg="#e8eceb",
    pressed_bg="#dce3e1",
    sidebar_hover="#dfe5e4",
    sidebar_pressed="#d2dbd9",
    card_selected_bg="#f2f9f7",
    table_grid="#dde3e6",
    table_alt_row="#f8f9fa",
    progress_bg="#e3e9e7",
    groove_bg="#b8c3c7",
    tooltip_bg="#1d1d1f",
    tooltip_text="#ffffff",
    primary_focus_border="#b5f7eb",
    danger_border="#c42b3b",
    danger_hover_bg="#fbd8dc",
    danger_pressed_bg="#f7c4ca",
    accent_pressed="#07473e",
)

DARK_PALETTE = ThemePalette(
    scheme="dark",
    bg_grouped="#141719",
    surface="#1e2226",
    surface_subtle="#252b30",
    sidebar_bg="#181c1f",
    sidebar_active="#1e3a37",
    sidebar_active_text="#7be3d2",
    label="#f2f4f5",
    label_secondary="#a4b0b5",
    accent_fill="#0c7466",
    accent_hover="#0f8474",
    accent_text="#54d1be",
    danger_text="#ff7582",
    danger_tint="#361c20",
    success_text="#5fd68d",
    warning_text="#f5b84c",
    disabled_text="#8b969c",
    disabled_bg="#262b30",
    border_control="#6f7d84",
    step_active_border="#4cb8a7",
    progress_chunk="#1f6b5f",
    badge_bg="#272e34",
    badge_text="#d8e2e6",
    focus_ring="#8ff0df",
    media_stage="#121619",
    line="#323a40",
    hover_bg="#2c3339",
    pressed_bg="#343d44",
    sidebar_hover="#232a2f",
    sidebar_pressed="#2b343a",
    card_selected_bg="#1b2b29",
    table_grid="#2b3238",
    table_alt_row="#22272c",
    progress_bg="#2b3238",
    groove_bg="#4b555c",
    tooltip_bg="#2b3238",
    tooltip_text="#f2f4f5",
    primary_focus_border="#8ff0df",
    danger_border="#d9616d",
    danger_hover_bg="#4a242a",
    danger_pressed_bg="#5c2c34",
    accent_pressed="#095e52",
)

VALID_PREFERENCES = ("system", "light", "dark")


def _resolve_scheme(app: QApplication | None, preference: str) -> str:
    if preference in ("light", "dark"):
        return preference
    if app is not None:
        hints = app.styleHints()
        if hints is not None and hints.colorScheme() == Qt.ColorScheme.Dark:
            return "dark"
    return "light"


_ASSET_DIR: tempfile.TemporaryDirectory[str] | None = None


def _asset_dir() -> Path:
    global _ASSET_DIR
    if _ASSET_DIR is None:
        _ASSET_DIR = tempfile.TemporaryDirectory(prefix="mediaslim_ui_")
        atexit.register(_ASSET_DIR.cleanup)
    return Path(_ASSET_DIR.name)


def _draw_combo_chevron(size: int, color: str) -> QPixmap:
    pixmap = QPixmap(size, size)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    pen = QPen(QColor(color), max(1.5, size * 0.12))
    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
    painter.setPen(pen)
    s = float(size)
    painter.drawLine(QPointF(s * 0.22, s * 0.36), QPointF(s * 0.50, s * 0.66))
    painter.drawLine(QPointF(s * 0.50, s * 0.66), QPointF(s * 0.78, s * 0.36))
    painter.end()
    return pixmap


def _combo_arrow_paths(p: ThemePalette) -> tuple[str, str]:
    root = _asset_dir()
    enabled_1x = root / f"combo_arrow_{p.scheme}.png"
    enabled_2x = root / f"combo_arrow_{p.scheme}@2x.png"
    disabled_1x = root / f"combo_arrow_{p.scheme}_disabled.png"
    disabled_2x = root / f"combo_arrow_{p.scheme}_disabled@2x.png"
    if not enabled_1x.exists():
        _draw_combo_chevron(14, p.label_secondary).save(str(enabled_1x))
        _draw_combo_chevron(28, p.label_secondary).save(str(enabled_2x))
    if not disabled_1x.exists():
        _draw_combo_chevron(14, p.disabled_text).save(str(disabled_1x))
        _draw_combo_chevron(28, p.disabled_text).save(str(disabled_2x))
    return enabled_1x.as_posix(), disabled_1x.as_posix()


def build_stylesheet(p: ThemePalette, base_pt: float) -> str:
    """Build complete QSS from semantic tokens using dynamic Qt point sizes."""
    base = max(10.0, float(base_pt))
    metric_pt = base * 2.2
    page_title_pt = base * 1.6
    section_pt = base * 1.15
    body_pt = base * 1.0
    caption_pt = max(9.0, base * 0.9)
    combo_arrow, combo_arrow_disabled = _combo_arrow_paths(p)

    return f"""
QWidget {{
    color: {p.label};
    font-size: {body_pt:.1f}pt;
}}
QMainWindow, QDialog, QWidget#reviewerRoot, QWidget#page, QWidget#appRoot {{
    background: {p.bg_grouped};
}}
QMenuBar {{
    background: {p.surface};
    color: {p.label};
    border-bottom: 1px solid {p.line};
    padding: 2px 6px;
}}
QMenuBar::item {{
    background: transparent;
    padding: 4px 10px;
    border-radius: 4px;
}}
QMenuBar::item:selected {{
    background: {p.sidebar_active};
    color: {p.sidebar_active_text};
}}
QMenu {{
    background: {p.surface};
    color: {p.label};
    border: 1px solid {p.line};
    padding: 4px;
}}
QMenu::item {{
    padding: 6px 24px 6px 12px;
    border-radius: 4px;
}}
QMenu::item:selected {{
    background: {p.sidebar_active};
    color: {p.sidebar_active_text};
}}
QMenu::item:disabled {{
    color: {p.disabled_text};
}}
QMenu::separator {{
    height: 1px;
    background: {p.line};
    margin: 4px 8px;
}}
QWidget#rail {{
    background: {p.sidebar_bg};
    border-right: 1px solid {p.line};
}}
QLabel#brandName {{
    color: {p.label};
    font-size: {section_pt:.1f}pt;
    font-weight: 700;
}}
QLabel#railSection {{
    color: {p.label_secondary};
    font-size: {caption_pt:.1f}pt;
    font-weight: 700;
    padding: 6px 10px 2px 10px;
}}
QFrame#railDivider {{
    background: {p.line};
    max-height: 1px;
    border: none;
}}
QPushButton#nav {{
    background: transparent;
    color: {p.label};
    text-align: left;
    font-weight: 600;
    min-height: 30px;
    padding: 4px 10px;
    border: 2px solid transparent;
    border-radius: 6px;
}}
QPushButton#nav[collapsed="true"] {{
    text-align: center;
    padding: 4px;
}}
QPushButton#nav:hover {{
    background: {p.sidebar_hover};
    border-color: transparent;
}}
QPushButton#nav:checked {{
    background: {p.sidebar_active};
    border: 2px solid transparent;
    color: {p.sidebar_active_text};
}}
QPushButton#nav:pressed {{
    background: {p.sidebar_pressed};
}}
QPushButton#nav:focus {{
    border: 2px solid {p.focus_ring};
}}
QPushButton#railToggle {{
    background: transparent;
    border: 2px solid transparent;
    border-radius: 6px;
    min-width: 28px;
    min-height: 28px;
    padding: 2px;
    color: {p.label};
}}
QPushButton#railToggle:hover {{
    background: {p.sidebar_hover};
}}
QPushButton#railToggle:focus {{
    border: 2px solid {p.focus_ring};
}}
QLabel#pageTitle {{
    font-size: {page_title_pt:.1f}pt;
    font-weight: 700;
    color: {p.label};
}}
QLabel#sectionTitle, QLabel#statusMain {{
    font-size: {section_pt:.1f}pt;
    font-weight: 700;
    color: {p.label};
}}
QLabel#metric {{
    color: {p.accent_text};
    font-size: {metric_pt:.1f}pt;
    font-weight: 700;
}}
QLabel#muted, QLabel#statusMeta, QLabel#stepDetail, QLabel#stepTiming, QLabel#imagePath {{
    color: {p.label_secondary};
}}
QLabel#stepDetail, QLabel#stepTiming, QLabel#imagePath, QLabel#caption {{
    font-size: {caption_pt:.1f}pt;
}}
QLabel#fileName, QLabel#stepTitle, QLabel#outcomePrimary {{
    font-weight: 700;
    color: {p.label};
}}
QLabel#outcomeSecondary {{
    font-size: {caption_pt:.1f}pt;
    color: {p.label_secondary};
}}
QLabel#outcomeSecondary[tone="positive"] {{
    color: {p.success_text};
    font-weight: 600;
}}
QLabel#outcomeSecondary[tone="negative"] {{
    color: {p.danger_text};
    font-weight: 600;
}}
QLabel#outcomeMessage {{
    color: {p.label_secondary};
}}
QLabel#outcomeMessage[tone="error"] {{
    color: {p.danger_text};
    font-weight: 600;
}}
QLabel#fieldError {{
    color: {p.danger_text};
    font-size: {caption_pt:.1f}pt;
    font-weight: 600;
}}
QLabel#notice {{
    color: {p.accent_text};
    font-weight: 600;
}}
QLabel#notice[error="true"] {{
    color: {p.danger_text};
}}
QLabel#recommendBadge {{
    background: {p.sidebar_active};
    color: {p.sidebar_active_text};
    border: 1px solid {p.step_active_border};
    border-radius: 6px;
    padding: 3px 8px;
    font-size: {caption_pt:.1f}pt;
    font-weight: 700;
}}
QFrame#panel, QFrame#toolbarCard, QFrame#actionBar, QFrame#imageCard, QFrame#surfaceCard {{
    background: {p.surface};
    border: 1px solid {p.line};
    border-radius: 10px;
}}
QFrame#emptyFolders, QFrame#stepCard, QFrame#metricPanel {{
    background: {p.surface_subtle};
    border: 1px solid {p.line};
    border-radius: 8px;
}}
QFrame#emptyState {{
    background: {p.surface};
    border: 1px solid {p.line};
    border-radius: 10px;
}}
QFrame#emptyState[embedded="true"] {{
    background: transparent;
    border: none;
    border-radius: 0px;
}}
QFrame#stepCard[state="active"] {{
    background: {p.sidebar_active};
    border-color: {p.step_active_border};
}}
QFrame#stepCard[state="failed"] {{
    background: {p.danger_tint};
    border-color: {p.danger_border};
}}
QFrame#stepCard[state="done"] {{
    background: {p.surface};
}}
QLabel#stepBadge {{
    color: {p.label_secondary};
    background: {p.badge_bg};
    border-radius: 12px;
    min-width: 24px;
    max-width: 24px;
    min-height: 24px;
    max-height: 24px;
    font-weight: 700;
}}
QLabel#stepBadge[state="active"], QLabel#stepBadge[state="done"] {{
    color: #ffffff;
    background: {p.accent_fill};
}}
QLabel#stepBadge[state="failed"] {{
    color: #ffffff;
    background: {p.danger_text};
}}
QFrame#taskPanel {{
    background: {p.surface};
    border-top: 1px solid {p.line};
}}
QFrame#imageCard[selected="true"] {{
    background: {p.card_selected_bg};
    border: 2px solid {p.accent_fill};
}}
QLabel#imagePreview {{
    background: {p.media_stage};
    color: #d8e2e6;
    border-radius: 6px;
}}
QWidget#mediaStage {{
    background: {p.media_stage};
}}
QPushButton, QToolButton {{
    background: {p.surface};
    border: 1px solid {p.border_control};
    border-radius: 6px;
    min-height: 28px;
    padding: 2px 10px;
    color: {p.label};
    font-weight: 600;
}}
QToolButton {{
    min-height: 28px;
    min-width: 28px;
    padding: 2px;
}}
QPushButton:hover, QToolButton:hover {{
    background: {p.hover_bg};
    border-color: {p.accent_text};
}}
QPushButton:pressed, QToolButton:pressed {{
    background: {p.pressed_bg};
}}
QPushButton:checked {{
    background: {p.accent_fill};
    border: 1px solid {p.accent_fill};
    color: #ffffff;
}}
QPushButton:checked:hover {{
    background: {p.accent_hover};
    border-color: {p.accent_hover};
}}
QPushButton:checked:focus {{
    border: 2px solid {p.primary_focus_border};
    padding: 1px 9px;
}}
QPushButton#disclosureHeader, QPushButton#adviceToggle {{
    background: {p.surface};
    border: 1px solid {p.line};
    border-radius: 8px;
    min-height: 24px;
    padding: 2px 10px;
    text-align: left;
    color: {p.label};
    font-weight: 600;
}}
QPushButton#disclosureHeader:hover, QPushButton#adviceToggle:hover {{
    background: {p.surface_subtle};
    border-color: {p.step_active_border};
}}
QPushButton#disclosureHeader:focus, QPushButton#adviceToggle:focus {{
    border: 2px solid {p.focus_ring};
    padding: 1px 9px;
}}
QFrame#segmented {{
    background: {p.surface_subtle};
    border: 1px solid {p.line};
    border-radius: 8px;
}}
QPushButton#segmentBtn {{
    background: transparent;
    border: 1px solid transparent;
    border-radius: 6px;
    min-height: 24px;
    padding: 2px 10px;
    color: {p.label};
    font-weight: 600;
}}
QPushButton#segmentBtn:hover {{
    background: {p.hover_bg};
    border-color: transparent;
}}
QPushButton#segmentBtn:checked {{
    background: {p.accent_fill};
    border: 1px solid {p.accent_fill};
    color: #ffffff;
}}
QPushButton#segmentBtn:checked:hover {{
    background: {p.accent_hover};
}}
QPushButton#segmentBtn:focus {{
    border: 2px solid {p.focus_ring};
    padding: 1px 9px;
}}
QPushButton#segmentBtn:checked:focus {{
    border: 2px solid {p.primary_focus_border};
    padding: 1px 9px;
}}
QPushButton#segmentBtn:disabled {{
    background: transparent;
    border-color: transparent;
    color: {p.disabled_text};
}}
QPushButton#segmentBtn:checked:disabled {{
    background: {p.disabled_bg};
    border: 1px solid {p.line};
    color: {p.disabled_text};
}}
QPushButton#primaryButton {{
    background: {p.accent_fill};
    border: 2px solid {p.accent_fill};
    padding: 1px 9px;
    color: #ffffff;
}}
QPushButton#primaryButton:hover {{
    background: {p.accent_hover};
    border-color: {p.accent_hover};
}}
QPushButton#primaryButton:pressed {{
    background: {p.accent_pressed};
}}
QPushButton#dangerButton {{
    background: {p.danger_tint};
    border: 1px solid {p.danger_border};
    color: {p.danger_text};
}}
QPushButton#dangerButton:hover {{
    background: {p.danger_hover_bg};
    border-color: {p.danger_text};
}}
QPushButton#dangerButton:pressed {{
    background: {p.danger_pressed_bg};
}}
QPushButton:disabled, QToolButton:disabled,
QPushButton:checked:disabled,
QPushButton#dangerButton:disabled,
QPushButton#disclosureHeader:disabled,
QPushButton#adviceToggle:disabled {{
    background: {p.disabled_bg};
    border: 1px solid {p.line};
    color: {p.disabled_text};
}}
QPushButton#primaryButton:disabled,
QPushButton#primaryButton:checked:disabled {{
    background: {p.disabled_bg};
    border: 2px solid {p.line};
    padding: 1px 9px;
    color: {p.disabled_text};
}}
QPushButton:focus, QToolButton:focus, QPushButton#dangerButton:focus {{
    border: 2px solid {p.focus_ring};
    padding: 1px 9px;
}}
QToolButton:focus {{
    padding: 1px;
}}
QPushButton#primaryButton:focus {{
    border: 2px solid {p.primary_focus_border};
    padding: 1px 9px;
}}
QListWidget, QLineEdit, QComboBox, QSpinBox, QDoubleSpinBox, QTableWidget, QTextBrowser {{
    background: {p.surface};
    color: {p.label};
    border: 1px solid {p.border_control};
    border-radius: 6px;
    padding: 4px 8px;
    selection-background-color: {p.sidebar_active};
    selection-color: {p.label};
}}
QTableWidget, QTextBrowser {{
    padding: 1px;
}}
QTextBrowser#guideBrowser {{
    background: {p.surface};
    color: {p.label};
    border: 1px solid {p.line};
    border-radius: 10px;
    padding: 12px 16px;
}}
QComboBox {{
    min-height: 26px;
    padding: 5px 28px 5px 10px;
}}
QComboBox::drop-down {{
    subcontrol-origin: padding;
    subcontrol-position: top right;
    width: 26px;
    border: none;
    background: transparent;
}}
QComboBox::down-arrow {{
    image: url({combo_arrow});
    width: 14px;
    height: 14px;
}}
QComboBox::down-arrow:disabled {{
    image: url({combo_arrow_disabled});
}}
QComboBox QAbstractItemView {{
    background: {p.surface};
    color: {p.label};
    border: 1px solid {p.line};
    selection-background-color: {p.sidebar_active};
    selection-color: {p.sidebar_active_text};
}}
QListWidget:focus, QLineEdit:focus, QSpinBox:focus,
QDoubleSpinBox:focus, QTableWidget:focus, QTextBrowser:focus {{
    border: 2px solid {p.focus_ring};
    padding: 3px 7px;
}}
QComboBox:focus {{
    border: 2px solid {p.focus_ring};
    padding: 4px 27px 4px 9px;
}}
QTableWidget:focus, QTextBrowser:focus {{
    padding: 0px;
}}
QTextBrowser#guideBrowser:focus {{
    border: 2px solid {p.focus_ring};
    padding: 11px 15px;
}}
QLineEdit[invalid="true"], QSpinBox[invalid="true"], QDoubleSpinBox[invalid="true"] {{
    border: 2px solid {p.danger_text};
    padding: 3px 7px;
}}
QSpinBox:disabled, QDoubleSpinBox:disabled, QComboBox:disabled, QLineEdit:disabled {{
    background: {p.disabled_bg};
    color: {p.disabled_text};
    border-color: {p.line};
}}
QTableWidget {{
    gridline-color: {p.table_grid};
    alternate-background-color: {p.table_alt_row};
}}
QHeaderView {{
    background: {p.surface_subtle};
    border: none;
    border-top-left-radius: 5px;
    border-top-right-radius: 5px;
}}
QHeaderView::section {{
    background: {p.surface_subtle};
    color: {p.label};
    font-weight: 700;
    padding: 6px 8px;
    border: none;
    border-right: 1px solid {p.line};
    border-bottom: 1px solid {p.line};
}}
QHeaderView::section:first {{
    border-top-left-radius: 5px;
}}
QHeaderView::section:last {{
    border-top-right-radius: 5px;
    border-right: none;
}}
QHeaderView::section:only-one {{
    border-top-left-radius: 5px;
    border-top-right-radius: 5px;
    border-right: none;
}}
QTableCornerButton::section {{
    background: {p.surface_subtle};
    border: none;
    border-bottom: 1px solid {p.line};
    border-top-left-radius: 5px;
}}
QTableWidget::item:selected {{
    background: {p.sidebar_active};
    color: {p.label};
}}
QListWidget::item {{
    min-height: 28px;
    padding: 4px 6px;
    border-radius: 4px;
}}
QListWidget::item:hover {{
    background: {p.surface_subtle};
}}
QListWidget::item:selected, QListWidget::item:selected:hover {{
    background: {p.sidebar_active};
    color: {p.sidebar_active_text};
}}
QCheckBox {{
    min-height: 26px;
    spacing: 8px;
    color: {p.label};
    border: 2px solid transparent;
    border-radius: 5px;
    padding: 1px 4px;
}}
QCheckBox:focus, QSlider:focus {{
    border: 2px solid {p.focus_ring};
    border-radius: 5px;
}}
QCheckBox:disabled {{
    color: {p.disabled_text};
}}
QSlider {{
    border: 2px solid transparent;
    border-radius: 5px;
    padding: 1px;
}}
QProgressBar#thinProgress {{
    min-height: 6px;
    max-height: 6px;
    border: none;
    border-radius: 3px;
    background: {p.progress_bg};
}}
QProgressBar#thinProgress::chunk {{
    background: {p.accent_fill};
    border-radius: 3px;
}}
QProgressBar#queueProgress {{
    min-height: 20px;
    max-height: 22px;
    border: 1px solid {p.line};
    border-radius: 5px;
    background: {p.progress_bg};
    color: {p.label};
    text-align: center;
    font-weight: 600;
}}
QProgressBar#queueProgress::chunk {{
    background: {p.progress_chunk};
    border-radius: 4px;
}}
QSlider::groove:horizontal {{
    background: {p.groove_bg};
    height: 4px;
    border-radius: 2px;
}}
QSlider::handle:horizontal {{
    background: {p.accent_fill};
    border: 1px solid {p.accent_hover};
    width: 14px;
    margin: -5px 0;
    border-radius: 7px;
}}
QSlider::handle:horizontal:hover {{
    background: {p.accent_hover};
}}
QScrollArea {{
    border: none;
    background: transparent;
}}
QScrollBar:vertical {{
    background: transparent;
    width: 10px;
    margin: 2px;
    border: none;
}}
QScrollBar::handle:vertical {{
    background: {p.groove_bg};
    min-height: 28px;
    border-radius: 3px;
}}
QScrollBar::handle:vertical:hover {{
    background: {p.border_control};
}}
QScrollBar::handle:vertical:pressed {{
    background: {p.accent_text};
}}
QScrollBar:horizontal {{
    background: transparent;
    height: 10px;
    margin: 2px;
    border: none;
}}
QScrollBar::handle:horizontal {{
    background: {p.groove_bg};
    min-width: 28px;
    border-radius: 3px;
}}
QScrollBar::handle:horizontal:hover {{
    background: {p.border_control};
}}
QScrollBar::handle:horizontal:pressed {{
    background: {p.accent_text};
}}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical,
QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical,
QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal,
QScrollBar::add-page:horizontal, QScrollBar::sub-page:horizontal {{
    background: none;
    border: none;
    width: 0px;
    height: 0px;
}}
QStatusBar {{
    background: {p.surface};
    color: {p.label_secondary};
    border-top: 1px solid {p.line};
    padding: 4px 12px;
}}
QStatusBar::item {{
    border: none;
}}
QToolTip {{
    color: {p.tooltip_text};
    background: {p.tooltip_bg};
    border: 1px solid {p.border_control};
    padding: 4px 6px;
}}
"""


def build_palette(p: ThemePalette) -> QPalette:
    """Populate all QPalette roles and disabled color states."""
    palette = QPalette()
    bg = QColor(p.bg_grouped)
    surface = QColor(p.surface)
    subtle = QColor(p.surface_subtle)
    text = QColor(p.label)
    secondary = QColor(p.label_secondary)
    accent = QColor(p.accent_fill)
    white = QColor("#ffffff")
    disabled_fg = QColor(p.disabled_text)
    disabled_bg = QColor(p.disabled_bg)
    line = QColor(p.line)
    control = QColor(p.border_control)
    tooltip_bg = QColor(p.tooltip_bg)
    tooltip_fg = QColor(p.tooltip_text)

    for group in (QPalette.ColorGroup.Active, QPalette.ColorGroup.Inactive):
        palette.setColor(group, QPalette.ColorRole.Window, bg)
        palette.setColor(group, QPalette.ColorRole.WindowText, text)
        palette.setColor(group, QPalette.ColorRole.Base, surface)
        palette.setColor(group, QPalette.ColorRole.AlternateBase, QColor(p.table_alt_row))
        palette.setColor(group, QPalette.ColorRole.Text, text)
        palette.setColor(group, QPalette.ColorRole.Button, surface)
        palette.setColor(group, QPalette.ColorRole.ButtonText, text)
        palette.setColor(group, QPalette.ColorRole.Highlight, accent)
        palette.setColor(group, QPalette.ColorRole.HighlightedText, white)
        palette.setColor(group, QPalette.ColorRole.PlaceholderText, secondary)
        palette.setColor(group, QPalette.ColorRole.ToolTipBase, tooltip_bg)
        palette.setColor(group, QPalette.ColorRole.ToolTipText, tooltip_fg)
        palette.setColor(group, QPalette.ColorRole.Mid, line)
        palette.setColor(group, QPalette.ColorRole.Dark, control)
        palette.setColor(group, QPalette.ColorRole.Light, subtle)
        palette.setColor(group, QPalette.ColorRole.Link, QColor(p.accent_text))
        palette.setColor(group, QPalette.ColorRole.LinkVisited, QColor(p.accent_text))

    palette.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.Window, bg)
    palette.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.WindowText, disabled_fg)
    palette.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.Base, disabled_bg)
    palette.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.AlternateBase, disabled_bg)
    palette.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.Text, disabled_fg)
    palette.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.Button, disabled_bg)
    palette.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.ButtonText, disabled_fg)
    palette.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.Highlight, line)
    palette.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.HighlightedText, disabled_fg)
    palette.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.PlaceholderText, disabled_fg)
    palette.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.ToolTipBase, tooltip_bg)
    palette.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.ToolTipText, tooltip_fg)
    palette.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.Mid, line)
    palette.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.Dark, line)
    palette.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.Light, disabled_bg)
    return palette


class ThemeManager(QObject):
    """Coordinate OS color-scheme tracking, in-app override, and live icon refresh."""

    theme_changed = Signal(object)

    def __init__(self) -> None:
        super().__init__()
        self._preference: str = "system"
        self._palette: ThemePalette = LIGHT_PALETTE
        self._app: QApplication | None = None
        self._connected_hints_id: int | None = None
        self._entries: dict[
            int, tuple[weakref.ref[QObject], dict[str, Callable[[ThemePalette], None]]]
        ] = {}

    @property
    def preference(self) -> str:
        return self._preference

    @property
    def palette(self) -> ThemePalette:
        return self._palette

    @property
    def scheme(self) -> str:
        return self._palette.scheme

    def _remove_entry(self, oid: int, expected_ref: weakref.ref[QObject]) -> None:
        current = self._entries.get(oid)
        if current is not None and current[0] is expected_ref:
            self._entries.pop(oid, None)

    def register(
        self,
        owner: QObject,
        callback: Callable[[ThemePalette], None],
        *,
        key: str = "default",
        invoke_now: bool = True,
    ) -> None:
        """Bind a theme refresh callback to the lifetime of owner."""
        oid = id(owner)
        entry = self._entries.get(oid)
        if entry is None or entry[0]() is not owner:
            callbacks: dict[str, Callable[[ThemePalette], None]] = {}
            ref: weakref.ref[QObject] = weakref.ref(
                owner, lambda r, k=oid: self._remove_entry(k, r)
            )
            self._entries[oid] = (ref, callbacks)
            owner.destroyed.connect(
                lambda _obj=None, k=oid, r=ref: self._remove_entry(k, r)
            )
        else:
            callbacks = entry[1]
        callbacks[key] = callback
        if invoke_now:
            try:
                callback(self._palette)
            except RuntimeError:
                self._remove_entry(oid, self._entries[oid][0])

    def refresh_owner(self, owner: QObject) -> None:
        """Re-invoke any theme callbacks registered on owner using the active palette."""
        oid = id(owner)
        entry = self._entries.get(oid)
        if entry is None or entry[0]() is not owner:
            return
        for callback in list(entry[1].values()):
            try:
                callback(self._palette)
            except RuntimeError:
                self._remove_entry(oid, entry[0])
                break

    def apply(self, app: QApplication, scheme: str = "system") -> ThemePalette:
        """Apply Light, Dark, or OS-following theme and notify all registered widgets."""
        normalized = scheme if scheme in VALID_PREFERENCES else "system"
        self._preference = normalized
        self._app = app
        hints = app.styleHints()
        if hints is not None and id(hints) != self._connected_hints_id:
            signal = getattr(hints, "colorSchemeChanged", None)
            if signal is not None and hasattr(signal, "connect"):
                signal.connect(self._on_system_scheme_changed)
            self._connected_hints_id = id(hints)
        return self._apply_resolved(app)

    def _on_system_scheme_changed(self, _color_scheme: object) -> None:
        if self._preference == "system" and self._app is not None:
            self._apply_resolved(self._app)

    def _apply_resolved(self, app: QApplication) -> ThemePalette:
        resolved = _resolve_scheme(app, self._preference)
        palette = DARK_PALETTE if resolved == "dark" else LIGHT_PALETTE
        self._palette = palette

        app.setStyle("Fusion")
        font = QFont(app.font())
        font.setFamilies(
            ["Segoe UI", "PingFang SC", "Microsoft YaHei UI", "Noto Sans CJK SC"]
        )
        base_pt = max(10.0, font.pointSizeF() if font.pointSizeF() > 0 else 10.0)
        font.setPointSizeF(base_pt)
        app.setFont(font)
        app.setPalette(build_palette(palette))
        app.setStyleSheet(build_stylesheet(palette, base_pt))
        app.setWindowIcon(glyph("brand", palette.accent_text, surface_fill=palette.surface))

        for oid, (ref, callbacks) in list(self._entries.items()):
            if ref() is None:
                self._remove_entry(oid, ref)
                continue
            for callback in list(callbacks.values()):
                try:
                    callback(palette)
                except RuntimeError:
                    self._remove_entry(oid, ref)
                    break
        self.theme_changed.emit(palette)
        return palette


_MANAGER: ThemeManager | None = None


def theme_manager() -> ThemeManager:
    """Return the process-wide ThemeManager singleton."""
    global _MANAGER
    if _MANAGER is None:
        _MANAGER = ThemeManager()
    return _MANAGER


def current_palette() -> ThemePalette:
    """Return the currently active Light or Dark ThemePalette."""
    return theme_manager().palette


def apply_appearance(app: QApplication, scheme: str = "system") -> ThemePalette:
    """Apply the shared MediaSlim Light/Dark palette, stylesheet, and OS listener."""
    return theme_manager().apply(app, scheme=scheme)


def text_label(text: str = "", role: str = "", *, wrap: bool = False) -> QLabel:
    """Create a plain-text QLabel with an optional QSS objectName."""
    label = QLabel(text)
    label.setTextFormat(Qt.TextFormat.PlainText)
    label.setObjectName(role)
    label.setWordWrap(wrap)
    return label


def _draw_glyph_pixmap(
    name: str, color: str, scale: int, surface_fill: str | None = None
) -> QPixmap:
    pixmap = QPixmap(24 * scale, 24 * scale)
    pixmap.setDevicePixelRatio(scale)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    pen = QPen(QColor(color), 1.75)
    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
    painter.setPen(pen)

    def cutout_rect(rect: QRectF, radius: float) -> None:
        if surface_fill is None:
            painter.save()
            painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_Clear)
            painter.setBrush(Qt.GlobalColor.transparent)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.drawRoundedRect(rect, radius, radius)
            painter.restore()
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.setPen(pen)
        else:
            painter.setBrush(QColor(surface_fill))
            painter.drawRoundedRect(rect, radius, radius)
            painter.setBrush(Qt.BrushStyle.NoBrush)

    if name in ("brand", "review"):
        painter.drawRoundedRect(QRectF(7, 4, 14, 13), 2.5, 2.5)
        front = QRectF(3, 8, 14, 13)
        cutout_rect(front, 2.5)
        painter.drawRoundedRect(front, 2.5, 2.5)
        painter.drawEllipse(QRectF(6.5, 11, 2.2, 2.2))
        painter.drawLine(6, 18, 10, 14)
        painter.drawLine(10, 14, 14, 18)
    elif name == "video":
        painter.drawRoundedRect(QRectF(3, 5, 13, 14), 2, 2)
        painter.drawLine(16, 10, 21, 7)
        painter.drawLine(21, 7, 21, 17)
        painter.drawLine(21, 17, 16, 14)
    elif name == "video_dedupe":
        painter.drawRoundedRect(QRectF(7, 4, 14, 12), 2, 2)
        front = QRectF(3, 8, 14, 12)
        cutout_rect(front, 2.0)
        painter.drawRoundedRect(front, 2, 2)
        painter.drawLine(8, 12, 13, 14)
        painter.drawLine(13, 14, 8, 16)
        painter.drawLine(8, 16, 8, 12)
    elif name == "audio":
        for x, y1, y2 in ((5, 9, 15), (9, 5, 19), (13, 8, 16), (17, 4, 20), (21, 10, 14)):
            painter.drawLine(x, y1, x, y2)
    elif name == "extract":
        painter.drawRoundedRect(QRectF(3, 5, 10, 14), 2, 2)
        painter.drawLine(14, 12, 21, 12)
        painter.drawLine(18, 9, 21, 12)
        painter.drawLine(18, 15, 21, 12)
    elif name == "image":
        painter.drawRoundedRect(QRectF(3, 4, 18, 16), 2.5, 2.5)
        painter.drawEllipse(QRectF(7.2, 7.8, 2.4, 2.4))
        painter.drawLine(5, 18, 10, 12)
        painter.drawLine(10, 12, 14, 16)
        painter.drawLine(13, 15, 16, 13)
        painter.drawLine(16, 13, 19, 18)
    elif name == "scan":
        for x, y, dx, dy in (
            (4, 4, 1, 1),
            (20, 4, -1, 1),
            (4, 20, 1, -1),
            (20, 20, -1, -1),
        ):
            painter.drawLine(x, y, x + 4 * dx, y)
            painter.drawLine(x, y, x, y + 4 * dy)
        painter.drawLine(7, 12, 17, 12)
    elif name == "output":
        painter.drawRoundedRect(QRectF(4, 5, 16, 14), 2, 2)
        painter.drawLine(4, 10, 20, 10)
        painter.drawLine(9, 14, 15, 14)
    elif name == "compare":
        painter.drawRoundedRect(QRectF(3, 5, 8, 14), 1.5, 1.5)
        painter.drawRoundedRect(QRectF(13, 5, 8, 14), 1.5, 1.5)
        painter.drawLine(12, 3, 12, 21)
    elif name == "guide":
        painter.drawRoundedRect(QRectF(5, 3, 14, 18), 2, 2)
        painter.drawLine(9, 8, 15, 8)
        painter.drawLine(9, 12, 15, 12)
        painter.drawLine(9, 16, 13, 16)
    elif name == "settings":
        for y, knob in ((5, 9), (12, 15), (19, 10)):
            painter.drawLine(4, y, knob - 2, y)
            painter.drawLine(knob + 2, y, 20, y)
            painter.drawEllipse(QRectF(knob - 2, y - 2, 4, 4))
    elif name == "add":
        painter.drawLine(5, 12, 19, 12)
        painter.drawLine(12, 5, 12, 19)
    elif name == "folder":
        painter.drawLine(3, 20, 3, 7)
        painter.drawLine(3, 7, 10, 7)
        painter.drawLine(10, 7, 12, 9)
        painter.drawLine(12, 9, 21, 9)
        painter.drawLine(21, 9, 21, 20)
        painter.drawLine(21, 20, 3, 20)
    elif name == "log":
        painter.drawRoundedRect(QRectF(6, 3, 12, 18), 2, 2)
        for y in (8, 12, 16):
            painter.drawLine(9, y, 15, y)
    elif name == "refresh":
        painter.drawArc(QRectF(5, 5, 14, 14), 40 * 16, 280 * 16)
        painter.drawLine(16, 5, 19, 8)
        painter.drawLine(19, 8, 15, 9)
    elif name == "play":
        path = QPainterPath()
        path.moveTo(7, 5)
        path.lineTo(19, 12)
        path.lineTo(7, 19)
        path.closeSubpath()
        painter.drawPath(path)
    elif name == "pause":
        painter.drawLine(8, 6, 8, 18)
        painter.drawLine(16, 6, 16, 18)
    elif name == "stop":
        painter.drawRoundedRect(QRectF(6, 6, 12, 12), 2, 2)
    elif name == "step_prev":
        painter.drawLine(6, 6, 6, 18)
        path = QPainterPath()
        path.moveTo(18, 6)
        path.lineTo(10, 12)
        path.lineTo(18, 18)
        path.closeSubpath()
        painter.drawPath(path)
    elif name == "step_next":
        path = QPainterPath()
        path.moveTo(6, 6)
        path.lineTo(14, 12)
        path.lineTo(6, 18)
        path.closeSubpath()
        painter.drawPath(path)
        painter.drawLine(18, 6, 18, 18)
    elif name == "fullscreen":
        painter.drawLine(4, 9, 4, 4)
        painter.drawLine(4, 4, 9, 4)
        painter.drawLine(15, 4, 20, 4)
        painter.drawLine(20, 4, 20, 9)
        painter.drawLine(4, 15, 4, 20)
        painter.drawLine(4, 20, 9, 20)
        painter.drawLine(15, 20, 20, 20)
        painter.drawLine(20, 20, 20, 15)
    elif name == "spectrum":
        painter.drawLine(4, 19, 20, 19)
        for x, top in ((6, 11), (10, 6), (14, 13), (18, 8)):
            painter.drawLine(x, 19, x, top)
    elif name == "waveform":
        path = QPainterPath(QPointF(3, 12))
        path.lineTo(6, 12)
        path.lineTo(8, 6)
        path.lineTo(11, 18)
        path.lineTo(14, 5)
        path.lineTo(17, 16)
        path.lineTo(19, 12)
        path.lineTo(21, 12)
        painter.drawPath(path)
    elif name == "split":
        painter.drawRoundedRect(QRectF(3, 4, 18, 16), 2, 2)
        painter.drawLine(12, 4, 12, 20)
    elif name == "sidebar":
        painter.drawRoundedRect(QRectF(3, 4, 18, 16), 2, 2)
        painter.drawLine(9, 4, 9, 20)
        painter.drawLine(5.5, 8.5, 6.8, 8.5)
        painter.drawLine(5.5, 11.5, 6.8, 11.5)
    elif name == "close":
        painter.drawLine(6, 6, 18, 18)
        painter.drawLine(18, 6, 6, 18)
    elif name == "chevron_up":
        painter.drawLine(6, 15, 12, 9)
        painter.drawLine(12, 9, 18, 15)
    elif name == "chevron_down":
        painter.drawLine(6, 9, 12, 15)
        painter.drawLine(12, 15, 18, 9)
    elif name == "chevron_right":
        painter.drawLine(9, 6, 15, 12)
        painter.drawLine(15, 12, 9, 18)
    painter.end()
    return pixmap


def glyph(name: str, color: str | None = None, surface_fill: str | None = None) -> QIcon:
    """Draw crisp hi-DPI outline icons on a shared 24-unit vector grid."""
    resolved_color = color or current_palette().accent_text
    icon = QIcon()
    for scale in (1, 2):
        icon.addPixmap(_draw_glyph_pixmap(name, resolved_color, scale, surface_fill))
    return icon


def nav_glyph(name: str, p: ThemePalette) -> QIcon:
    """Build a dual-state sidebar icon supporting unchecked/checked/disabled colors."""
    icon = QIcon()
    for scale in (1, 2):
        off_pm = _draw_glyph_pixmap(name, p.label_secondary, scale, surface_fill=None)
        on_pm = _draw_glyph_pixmap(name, p.sidebar_active_text, scale, surface_fill=None)
        disabled_pm = _draw_glyph_pixmap(name, p.disabled_text, scale, surface_fill=None)
        icon.addPixmap(off_pm, QIcon.Mode.Normal, QIcon.State.Off)
        icon.addPixmap(on_pm, QIcon.Mode.Normal, QIcon.State.On)
        icon.addPixmap(off_pm, QIcon.Mode.Active, QIcon.State.Off)
        icon.addPixmap(on_pm, QIcon.Mode.Active, QIcon.State.On)
        icon.addPixmap(disabled_pm, QIcon.Mode.Disabled, QIcon.State.Off)
        icon.addPixmap(disabled_pm, QIcon.Mode.Disabled, QIcon.State.On)
    return icon


def button_glyph(name: str, enabled_color: str, disabled_color: str) -> QIcon:
    """Build a hi-DPI vector icon with explicit Normal/Active and Disabled pixmaps."""
    icon = QIcon()
    for scale in (1, 2):
        normal_pm = _draw_glyph_pixmap(name, enabled_color, scale)
        disabled_pm = _draw_glyph_pixmap(name, disabled_color, scale)
        icon.addPixmap(normal_pm, QIcon.Mode.Normal, QIcon.State.Off)
        icon.addPixmap(normal_pm, QIcon.Mode.Normal, QIcon.State.On)
        icon.addPixmap(normal_pm, QIcon.Mode.Active, QIcon.State.Off)
        icon.addPixmap(normal_pm, QIcon.Mode.Active, QIcon.State.On)
        icon.addPixmap(disabled_pm, QIcon.Mode.Disabled, QIcon.State.Off)
        icon.addPixmap(disabled_pm, QIcon.Mode.Disabled, QIcon.State.On)
    return icon


def _button_icon_color(button: QAbstractButton, p: ThemePalette) -> str:
    role = button.objectName()
    if role == "primaryButton":
        return "#ffffff"
    if role == "dangerButton":
        return p.danger_text
    if role == "railToggle":
        return p.label_secondary
    if role in ("disclosureHeader", "adviceToggle"):
        return p.accent_text
    if button.isCheckable() and button.isChecked():
        return "#ffffff"
    return p.accent_text


def apply_themed_icon(
    button: QAbstractButton,
    icon_name: str,
    *,
    size: int = 18,
    role: str = "",
) -> None:
    """Bind a live-updating vector icon to a button across Light/Dark and enabled changes."""
    button.setProperty("_themed_icon_name", icon_name)
    button.setProperty("_themed_icon_role", role)
    button.setIconSize(QSize(size, size))

    btn_ref = weakref.ref(button)

    def _refresh(p: ThemePalette) -> None:
        target = btn_ref()
        if target is None:
            return
        current_name = str(target.property("_themed_icon_name") or icon_name)
        current_role = str(target.property("_themed_icon_role") or role)
        if not current_name:
            return
        if current_role == "nav" or target.objectName() == "nav":
            target.setIcon(nav_glyph(current_name, p))
        else:
            target.setIcon(
                button_glyph(
                    current_name,
                    _button_icon_color(target, p),
                    p.disabled_text,
                )
            )

    theme_manager().register(button, _refresh, key="icon", invoke_now=True)
    if (
        button.isCheckable()
        and role != "nav"
        and button.objectName() != "nav"
        and not button.property("_themed_icon_toggled_bound")
    ):
        button.setProperty("_themed_icon_toggled_bound", True)
        button.toggled.connect(lambda _checked: _refresh(current_palette()))


def apply_themed_pixmap(
    label: QLabel,
    icon_name: str,
    *,
    size: int = 24,
    accent: bool = True,
) -> None:
    """Bind a live-updating vector pixmap to a QLabel."""
    label.setProperty("_themed_pixmap_name", icon_name)
    lbl_ref = weakref.ref(label)

    def _refresh(p: ThemePalette) -> None:
        target = lbl_ref()
        if target is None:
            return
        current_name = str(target.property("_themed_pixmap_name") or icon_name)
        if not current_name:
            return
        color = p.accent_text if accent else p.label_secondary
        pm = glyph(current_name, color).pixmap(QSize(size, size))
        target.setPixmap(pm)

    theme_manager().register(label, _refresh, key="pixmap", invoke_now=True)


def text_button(
    text: str,
    role: str = "",
    icon_name: str = "",
    *,
    icon_size: int = 18,
) -> QPushButton:
    """Create a QPushButton with standard hand cursor and optional themed icon."""
    button = QPushButton(text)
    if role:
        button.setObjectName(role)
    button.setCursor(Qt.CursorShape.PointingHandCursor)
    if icon_name:
        apply_themed_icon(button, icon_name, size=icon_size, role=role)
    return button


def page_scroll(widget: QWidget) -> QScrollArea:
    """Wrap a page widget in a vertical-only transparent scroll area."""
    scroll = QScrollArea()
    scroll.setWidgetResizable(True)
    scroll.setFrameShape(QFrame.Shape.NoFrame)
    scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
    scroll.setWidget(widget)
    return scroll


def repolish(widget: QWidget) -> None:
    """Re-evaluate dynamic QSS properties and themed icon state on a widget."""
    style = widget.style()
    if style is not None:
        style.unpolish(widget)
        style.polish(widget)
    theme_manager().refresh_owner(widget)
    widget.update()
