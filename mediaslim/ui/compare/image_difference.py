"""Bounded, in-memory visual difference of two decoded image regions."""
from __future__ import annotations

from PySide6.QtCore import Qt, QRectF
from PySide6.QtGui import QImage, QPainter


def visual_difference(source: QImage, output: QImage) -> QImage:
    """Return amplified absolute RGB differences over white, aligned by image extent.

    The result describes visible decoded colors, including transparency against
    white. It is not a perceptual quality score or a byte comparison.
    """
    size = source.size()
    flattened: list[QImage] = []
    for image in (source, output):
        opaque = QImage(size, QImage.Format.Format_RGB32)
        opaque.fill(Qt.GlobalColor.white)
        painter = QPainter(opaque)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, image.size() != size)
        painter.drawImage(QRectF(0, 0, size.width(), size.height()), image)
        painter.end()
        flattened.append(opaque)
    difference = flattened[0]
    painter = QPainter(difference)
    painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_Difference)
    painter.drawImage(0, 0, flattened[1])
    painter.end()
    boosted = QImage(size, QImage.Format.Format_RGB32)
    boosted.fill(Qt.GlobalColor.black)
    painter = QPainter(boosted)
    painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_Plus)
    for _ in range(4):
        painter.drawImage(0, 0, difference)
    painter.end()
    return boosted
