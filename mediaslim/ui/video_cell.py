"""Compact two-line queue titles with readable metadata badges."""

from PySide6.QtCore import QRect, QRectF, QSize, Qt
from PySide6.QtGui import QColor, QIcon, QPainter, QPen, QTextOption
from PySide6.QtWidgets import QStyle, QStyledItemDelegate

from mediaslim.ui.theme import INK, TEAL_SELECTION


class VideoCellDelegate(QStyledItemDelegate):
    """Paint media details without placing interactive widgets over row selection."""

    def sizeHint(self, option, index) -> QSize:
        return QSize(320, 104)

    def paint(self, painter: QPainter, option, index) -> None:
        painter.save()
        selected = bool(option.state & QStyle.StateFlag.State_Selected)
        painter.fillRect(option.rect, QColor(TEAL_SELECTION if selected else "#ffffff"))
        content_x = option.rect.x() + 8
        available = option.rect.width() - 16
        icon = index.data(Qt.ItemDataRole.DecorationRole)
        if isinstance(icon, QIcon) and not icon.isNull():
            pixmap = icon.pixmap(QSize(88, 50))
            painter.drawPixmap(QRect(content_x, option.rect.y() + 27, 88, 50), pixmap)
            content_x += 96
            available -= 96
        available = max(available, 1)
        painter.setPen(QColor(INK))
        title = QRect(content_x, option.rect.y() + 2, available, 30)
        painter.save()
        painter.setClipRect(title)
        text_option = QTextOption(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
        text_option.setWrapMode(QTextOption.WrapMode.WrapAnywhere)
        painter.drawText(
            QRectF(title),
            str(index.data(Qt.ItemDataRole.DisplayRole) or ""),
            text_option,
        )
        painter.restore()
        badges = index.data(Qt.ItemDataRole.UserRole) or []
        metrics = painter.fontMetrics()
        x = content_x
        y = option.rect.y() + 34
        last_x = content_x + available
        for label, background in badges:
            width = min(metrics.horizontalAdvance(label) + 16, available)
            if x + width > last_x and x > content_x:
                x = content_x
                y += 22
            if y + 20 > option.rect.bottom() - 2:
                break
            tag = QRect(x, y, width, 20)
            painter.setBrush(QColor(background))
            painter.setPen(QPen(QColor("#8ea59f")))
            painter.drawRoundedRect(tag, 5, 5)
            painter.setPen(QColor(INK))
            painter.drawText(
                tag.adjusted(7, 0, -7, 0),
                Qt.AlignmentFlag.AlignCenter,
                metrics.elidedText(label, Qt.TextElideMode.ElideRight, max(0, width - 14)),
            )
            x += width + 5
        painter.restore()
