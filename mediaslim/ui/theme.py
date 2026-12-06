"""Unified Deep-Teal / Swiss-minimal visual tokens, QSS, and crisp vector icons."""

from __future__ import annotations

from PySide6.QtCore import QRectF, QSize, Qt
from PySide6.QtGui import QColor, QFont, QIcon, QPainter, QPalette, QPen, QPixmap
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QLabel,
    QPushButton,
    QScrollArea,
    QWidget,
)

BACKGROUND = "#eef2f0"
SURFACE = "#ffffff"
TINT = "#f4f7f5"
INK = "#172f32"
MUTED = "#465f60"
LINE = "#d0dfdb"
CONTROL = "#718984"
TEAL = "#116052"
TEAL_HOVER = "#084f43"
TEAL_TINT = "#e0f2eb"
TEAL_SELECTION = "#dcefe8"
RAIL = "#152c30"
RAIL_TEXT = "#c4d8d4"
RAIL_ACTIVE = "#254744"
RAIL_ACCENT = "#79dcbf"
DANGER = "#a12838"
DANGER_TINT = "#fff1f1"
FOCUS = "#007568"

APP_STYLE = f"""
QWidget {{
    color: {INK};
}}
QMainWindow, QDialog, QWidget#reviewerRoot, QWidget#page, QWidget#appRoot {{
    background: {BACKGROUND};
}}
QWidget#rail {{
    background: {RAIL};
}}
QLabel#brandName {{
    color: #ffffff;
    font-size: 20px;
    font-weight: 750;
}}
QLabel#railSection {{
    color: #8cb2ab;
    font-size: 11px;
    font-weight: 700;
    padding: 6px 10px 2px 10px;
}}
QLabel#railHint {{
    color: {RAIL_TEXT};
    font-size: 11px;
    padding: 2px 6px 0 6px;
}}
QFrame#railDivider {{
    background: #2f4b4e;
    max-height: 1px;
    border: none;
}}
QPushButton#nav {{
    background: transparent;
    color: #e7f1ef;
    text-align: left;
    font-weight: 600;
    min-height: 32px;
    padding: 4px 10px;
    border: 2px solid transparent;
    border-radius: 6px;
}}
QPushButton#nav:hover {{
    background: #213c40;
    border-color: transparent;
}}
QPushButton#nav:checked {{
    background: {RAIL_ACTIVE};
    border: 2px solid transparent;
    border-left: 3px solid {RAIL_ACCENT};
    color: #ffffff;
}}
QPushButton#nav:pressed {{
    background: #315450;
}}
QPushButton#nav:focus {{
    border-color: {RAIL_ACCENT};
}}
QLabel#pageTitle {{
    font-size: 22px;
    font-weight: 750;
    color: {INK};
}}
QLabel#sectionTitle, QLabel#statusMain {{
    font-size: 15px;
    font-weight: 700;
    color: {INK};
}}
QLabel#metric {{
    color: {TEAL};
    font-size: 34px;
    font-weight: 750;
}}
QLabel#muted, QLabel#statusMeta, QLabel#stepDetail, QLabel#stepTiming {{
    color: {MUTED};
}}
QLabel#fileName, QLabel#stepTitle {{
    font-weight: 700;
    color: {INK};
}}
QLabel#stepDetail, QLabel#stepTiming, QLabel#imagePath {{
    color: {MUTED};
    font-size: 12px;
}}
QLabel#notice {{
    color: {TEAL};
    font-weight: 600;
}}
QLabel#notice[error="true"] {{
    color: {DANGER};
}}
QFrame#panel, QFrame#toolbarCard, QFrame#actionBar, QFrame#imageCard {{
    background: {SURFACE};
    border: 1px solid {LINE};
    border-radius: 10px;
}}
QGroupBox {{
    background: {SURFACE};
    border: 1px solid {LINE};
    border-radius: 10px;
    margin-top: 12px;
    padding: 10px 10px 8px 10px;
    font-weight: 700;
    color: {INK};
}}
QGroupBox::title {{
    subcontrol-origin: margin;
    left: 12px;
    padding: 0 6px;
    background: {SURFACE};
    border-radius: 4px;
    color: {TEAL};
}}
QFrame#emptyFolders, QFrame#stepCard, QFrame#metricPanel {{
    background: {TINT};
    border: 1px solid {LINE};
    border-radius: 8px;
}}
QFrame#stepCard[state="active"] {{
    background: {TEAL_TINT};
    border-color: #6b9e92;
}}
QFrame#stepCard[state="failed"] {{
    background: {DANGER_TINT};
    border-color: #d9949d;
}}
QFrame#stepCard[state="done"] {{
    background: {SURFACE};
}}
QLabel#stepBadge {{
    color: {MUTED};
    background: #e5edeb;
    border-radius: 12px;
    min-width: 24px;
    max-width: 24px;
    min-height: 24px;
    max-height: 24px;
    font-weight: 700;
}}
QLabel#stepBadge[state="active"], QLabel#stepBadge[state="done"] {{
    color: #ffffff;
    background: {TEAL};
}}
QLabel#stepBadge[state="failed"] {{
    color: #ffffff;
    background: {DANGER};
}}
QFrame#taskPanel {{
    background: {SURFACE};
    border-top: 1px solid {LINE};
}}
QFrame#imageCard[selected="true"] {{
    background: #f7fcfa;
    border: 2px solid {TEAL};
}}
QLabel#imagePreview {{
    background: #e6efeb;
    border-radius: 6px;
}}
QPushButton, QToolButton {{
    background: {SURFACE};
    border: 1px solid {CONTROL};
    border-radius: 6px;
    min-height: 30px;
    padding: 2px 10px;
    color: {INK};
    font-weight: 600;
}}
QToolButton {{
    min-height: 0px;
    padding: 0px;
}}
QPushButton:hover, QToolButton:hover {{
    background: {TINT};
    border-color: {TEAL};
}}
QPushButton:pressed, QToolButton:pressed {{
    background: #dce8e4;
}}
QPushButton:checked {{
    background: {TEAL};
    border-color: {TEAL};
    color: #ffffff;
}}
QPushButton:checked:hover {{
    background: {TEAL_HOVER};
    border-color: {TEAL_HOVER};
}}
QPushButton#primaryButton {{
    background: {TEAL};
    border: 2px solid {TEAL};
    color: #ffffff;
}}
QPushButton#primaryButton:hover {{
    background: {TEAL_HOVER};
    border-color: {TEAL_HOVER};
}}
QPushButton#primaryButton:pressed {{
    background: #003f36;
}}
QPushButton#dangerButton {{
    background: {DANGER_TINT};
    border: 1px solid #be6670;
    color: {DANGER};
}}
QPushButton#dangerButton:hover {{
    background: #ffe0e3;
    border-color: {DANGER};
}}
QPushButton#dangerButton:pressed {{
    background: #ffced4;
}}
QPushButton:disabled, QToolButton:disabled,
QPushButton#primaryButton:disabled, QPushButton#dangerButton:disabled {{
    background: #e9efed;
    border: 1px solid #cbd8d5;
    color: #546967;
}}
QPushButton:focus, QToolButton:focus,
QPushButton#primaryButton:focus, QPushButton#dangerButton:focus {{
    border: 2px solid {FOCUS};
}}
QPushButton#primaryButton:focus {{
    border-color: #98e0c8;
}}
QListWidget, QLineEdit, QComboBox, QSpinBox, QDoubleSpinBox, QTableWidget, QTextBrowser {{
    background: {SURFACE};
    color: {INK};
    border: 1px solid {CONTROL};
    border-radius: 6px;
    padding: 4px 8px;
    selection-background-color: {TEAL_SELECTION};
    selection-color: {INK};
}}
QTableWidget, QTextBrowser {{
    padding: 0px;
}}
QComboBox {{
    min-height: 28px;
}}
QListWidget:focus, QLineEdit:focus, QComboBox:focus, QSpinBox:focus,
QDoubleSpinBox:focus, QTableWidget:focus {{
    border: 2px solid {FOCUS};
}}
QTableWidget {{
    gridline-color: #dce6e3;
    alternate-background-color: #fafcfb;
}}
QHeaderView::section {{
    background: {TINT};
    color: {INK};
    font-weight: 700;
    padding: 6px 8px;
    border: none;
    border-right: 1px solid {LINE};
    border-bottom: 1px solid {LINE};
}}
QTableWidget::item:selected {{
    background: {TEAL_SELECTION};
    color: {INK};
}}
QListWidget::item {{
    min-height: 28px;
    padding: 4px 6px;
    border-radius: 4px;
}}
QListWidget::item:hover {{
    background: {TINT};
}}
QListWidget::item:selected, QListWidget::item:selected:hover {{
    background: {TEAL_SELECTION};
    color: {INK};
}}
QCheckBox {{
    min-height: 26px;
    spacing: 8px;
    color: {INK};
}}
QCheckBox:focus, QSlider:focus {{
    border: 1px solid {FOCUS};
    border-radius: 4px;
}}
QCheckBox:disabled {{
    color: {MUTED};
}}
QProgressBar#thinProgress {{
    min-height: 6px;
    max-height: 6px;
    border: none;
    border-radius: 3px;
    background: #dce8e4;
}}
QProgressBar#thinProgress::chunk {{
    background: {TEAL};
    border-radius: 3px;
}}
QProgressBar#queueProgress {{
    min-height: 20px;
    max-height: 22px;
    border: 1px solid {LINE};
    border-radius: 5px;
    background: #e9f0ed;
    color: {INK};
    text-align: center;
    font-weight: 600;
}}
QProgressBar#queueProgress::chunk {{
    background: #8fd2bf;
    border-radius: 4px;
}}
QSlider::groove:horizontal {{
    background: #a8bdb7;
    height: 4px;
    border-radius: 2px;
}}
QSlider::handle:horizontal {{
    background: {TEAL};
    border: 1px solid #08483f;
    width: 14px;
    margin: -5px 0;
    border-radius: 7px;
}}
QSlider::handle:horizontal:hover {{
    background: {TEAL_HOVER};
}}
QScrollArea {{
    border: none;
    background: transparent;
}}
QStatusBar {{
    background: {SURFACE};
    color: {MUTED};
    border-top: 1px solid {LINE};
}}
QToolTip {{
    color: #ffffff;
    background: {RAIL};
    border: 1px solid {CONTROL};
    padding: 4px 6px;
}}
"""


def apply_appearance(app: QApplication) -> None:
    """Apply the shared MediaSlim Deep-Teal light palette and stylesheet."""
    app.setStyle("Fusion")
    font = QFont(app.font())
    font.setFamilies(
        ["Segoe UI", "PingFang SC", "Microsoft YaHei UI", "Noto Sans CJK SC"]
    )
    font.setPointSizeF(max(10.0, font.pointSizeF()))
    app.setFont(font)
    palette = QPalette(app.palette())
    for role, color in (
        (QPalette.ColorRole.Window, BACKGROUND),
        (QPalette.ColorRole.WindowText, INK),
        (QPalette.ColorRole.Base, SURFACE),
        (QPalette.ColorRole.Text, INK),
        (QPalette.ColorRole.Button, SURFACE),
        (QPalette.ColorRole.ButtonText, INK),
        (QPalette.ColorRole.Highlight, TEAL),
        (QPalette.ColorRole.HighlightedText, SURFACE),
    ):
        palette.setColor(role, QColor(color))
    app.setPalette(palette)
    app.setStyleSheet(APP_STYLE)
    app.setWindowIcon(glyph("brand", "#78cdb8"))


def text_label(text: str = "", role: str = "", *, wrap: bool = False) -> QLabel:
    """Create a plain-text QLabel with an optional QSS objectName."""
    label = QLabel(text)
    label.setTextFormat(Qt.TextFormat.PlainText)
    label.setObjectName(role)
    label.setWordWrap(wrap)
    return label


def glyph(name: str, color: str = TEAL) -> QIcon:
    """Draw crisp hi-DPI outline icons on a shared 24-unit vector grid."""
    icon = QIcon()
    for scale in (1, 2):
        pixmap = QPixmap(24 * scale, 24 * scale)
        pixmap.setDevicePixelRatio(scale)
        pixmap.fill(Qt.GlobalColor.transparent)
        painter = QPainter(pixmap)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        pen = QPen(QColor(color), 1.75)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        painter.setPen(pen)

        if name in ("brand", "review"):
            painter.drawRoundedRect(QRectF(7, 4, 14, 13), 2.5, 2.5)
            painter.setBrush(QColor(RAIL if name == "brand" else RAIL_ACTIVE))
            painter.drawRoundedRect(QRectF(3, 8, 14, 13), 2.5, 2.5)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawEllipse(QRectF(6.5, 11, 2.2, 2.2))
            painter.drawLine(6, 18, 10, 14)
            painter.drawLine(10, 14, 14, 18)
        elif name == "video":
            painter.drawRoundedRect(QRectF(3, 5, 13, 14), 2, 2)
            painter.drawLine(16, 10, 21, 7)
            painter.drawLine(21, 7, 21, 17)
            painter.drawLine(21, 17, 16, 14)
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
        painter.end()
        icon.addPixmap(pixmap)
    return icon


def text_button(text: str, role: str = "", icon_name: str = "") -> QPushButton:
    """Create a QPushButton with standard hand cursor and optional themed icon."""
    button = QPushButton(text)
    if role:
        button.setObjectName(role)
    button.setCursor(Qt.CursorShape.PointingHandCursor)
    if icon_name:
        button.setIcon(glyph(icon_name, "#a6e1d2" if role == "nav" else TEAL))
        button.setIconSize(QSize(18, 18))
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
    """Re-evaluate dynamic QSS properties on a widget."""
    style = widget.style()
    if style is not None:
        style.unpolish(widget)
        style.polish(widget)
    widget.update()
