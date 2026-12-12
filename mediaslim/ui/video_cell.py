"""Compact queue titles with dynamic fontMetrics sizing and theme-aware metadata pills."""

from __future__ import annotations

from PySide6.QtCore import QRect, QRectF, QSize, Qt
from PySide6.QtGui import QColor, QFontMetrics, QIcon, QPainter, QPalette, QPen, QTextOption
from PySide6.QtWidgets import QStyle, QStyledItemDelegate, QStyleOptionViewItem

from mediaslim.ui.theme import current_palette


def _is_codec_badge(label: str, background_hint: str) -> bool:
    low_label = label.lower()
    low_bg = background_hint.lower()
    if label.startswith("音轨 "):
        return True
    if low_bg in {"#e5f3f1", "#e0f2eb"}:
        return True
    if low_bg == "#e3f4e7" and "fps" not in low_label:
        return True
    return False


def row_height_for_font(metrics: QFontMetrics) -> int:
    """Compute comfortable row height from active font metrics."""
    line_h = metrics.height()
    pill_h = max(20, line_h + 4)
    title_h = max(24, int(line_h * 1.45))
    return max(92, title_h + pill_h * 2 + 22)


class VideoCellDelegate(QStyledItemDelegate):
    """Paint media details without placing interactive widgets over row selection."""

    def sizeHint(self, option: QStyleOptionViewItem, index) -> QSize:
        return QSize(320, row_height_for_font(option.fontMetrics))

    def paint(self, painter: QPainter, option: QStyleOptionViewItem, index) -> None:
        painter.save()
        palette = current_palette()
        selected = bool(option.state & QStyle.StateFlag.State_Selected)
        if selected:
            bg_color = QColor(palette.sidebar_active)
        elif option.features & QStyleOptionViewItem.ViewItemFeature.Alternate:
            bg_color = option.palette.color(QPalette.ColorRole.AlternateBase)
        else:
            bg_color = option.palette.color(QPalette.ColorRole.Base)
        painter.fillRect(option.rect, bg_color)

        metrics = option.fontMetrics
        line_h = metrics.height()
        pill_h = max(20, line_h + 4)
        title_h = max(24, min(36, int(line_h * 1.45)))

        content_x = option.rect.x() + 8
        available = option.rect.width() - 16
        icon = index.data(Qt.ItemDataRole.DecorationRole)
        if isinstance(icon, QIcon) and not icon.isNull():
            thumb_w, thumb_h = 88, 50
            thumb_y = option.rect.y() + max(6, (option.rect.height() - thumb_h) // 2)
            pixmap = icon.pixmap(QSize(thumb_w, thumb_h))
            painter.drawPixmap(QRect(content_x, thumb_y, thumb_w, thumb_h), pixmap)
            content_x += thumb_w + 8
            available -= thumb_w + 8
        available = max(available, 1)

        painter.setPen(QColor(palette.label))
        title = QRect(content_x, option.rect.y() + 5, available, title_h)
        painter.save()
        painter.setClipRect(title)
        text_option = QTextOption(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        text_option.setWrapMode(QTextOption.WrapMode.NoWrap)
        elided_title = metrics.elidedText(
            str(index.data(Qt.ItemDataRole.DisplayRole) or ""),
            Qt.TextElideMode.ElideMiddle,
            available,
        )
        painter.drawText(QRectF(title), elided_title, text_option)
        painter.restore()

        badges = index.data(Qt.ItemDataRole.UserRole) or []
        x = content_x
        y = option.rect.y() + 8 + title_h
        last_x = content_x + available
        for label, bg_hint in badges:
            width = min(metrics.horizontalAdvance(label) + 16, available)
            if x + width > last_x and x > content_x:
                x = content_x
                y += pill_h + 4
            if y + pill_h > option.rect.bottom() - 4:
                break
            tag = QRect(x, y, width, pill_h)
            if _is_codec_badge(label, str(bg_hint)):
                pill_bg = QColor(palette.sidebar_active)
                pill_border = QColor(palette.step_active_border)
                pill_fg = QColor(palette.sidebar_active_text)
            else:
                pill_bg = QColor(palette.badge_bg)
                pill_border = QColor(palette.line)
                pill_fg = QColor(palette.badge_text)

            painter.setBrush(pill_bg)
            painter.setPen(QPen(pill_border, 1))
            painter.drawRoundedRect(tag, 5, 5)
            painter.setPen(pill_fg)
            painter.drawText(
                tag.adjusted(7, 0, -7, 0),
                Qt.AlignmentFlag.AlignCenter,
                metrics.elidedText(label, Qt.TextElideMode.ElideRight, max(0, width - 14)),
            )
            x += width + 5
        painter.restore()
