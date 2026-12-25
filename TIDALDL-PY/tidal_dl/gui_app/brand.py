"""The Tidekeeper logo, drawn from the same paths as ``assets/tidekeeper-banner.svg``.

Painting the paths keeps the logo sharp at every size and display scale, and
means the packaged apps need no image files or SVG plugin.
"""

from __future__ import annotations

import re
from functools import lru_cache

from PySide6.QtCore import QPointF, QRectF, QSize, Qt
from PySide6.QtGui import QColor, QIcon, QLinearGradient, QPainter, QPainterPath, QPen, QPixmap
from PySide6.QtWidgets import QWidget

LIGHT = "#EEF5FF"
MARK_BOUNDS = QRectF(105.5, 84.5, 400, 400)
LOGO_BOUNDS = QRectF(112, 90, 1736, 389)

# (gradient start x, y, end x, y, colour stops, path)
_MARK = (
    ((113, 300, 468, 150), ((0, "#A9C9F2"), (0.55, "#D9E8FC"), (1, "#FFFFFF")),
     "M467.6 181.6C439.1 122.6 377.4 90.4 312 90.4C208.5 90.4 112.8 176.1 112.8 280C112.8 293.7 113.2 305.8 "
     "115.6 319.5C128.1 216.5 206.1 116.3 323 116.3C378.5 116.3 428 136 467.6 181.6Z"),
    ((130, 230, 498, 390), ((0, "#FFFFFF"), (0.55, "#DCEAFD"), (1, "#A9C9F2")),
     "M126.2 361.6C142.7 347.8 166.3 339 188 339C223.9 339 256.9 359.5 290 376C317.4 389.6 351.7 398.9 382 "
     "398.9C425 398.9 472 378.5 498.6 344.4C466.8 362.3 434.8 370.9 399 370.9C336.7 370.9 234.4 326.7 234.4 "
     "273.5C234.4 255 248.9 240.3 267 240.3C275.4 240.3 284.8 244.8 291 250.6C284.9 226.6 261.8 212.8 236.5 "
     "212.8C176 212.8 113.1 300.2 126.2 361.6Z"),
    ((130, 370, 485, 410), ((0, "#0FB5A9"), (0.5, "#1BCABB"), (1, "#5CEBD8")),
     "M130.4 384.2C145 366.1 169.1 357.9 191 357.9C225.3 357.9 250.8 375.3 280 389.6C313.2 405.8 347 417.1 384 "
     "417.1C419.4 417.1 459.7 402.6 484.8 376.8C460.6 420.2 418.2 441.9 368 441.9C325.9 441.9 293.5 427.7 255 "
     "408.9C225.5 394.5 199.4 379.1 163 379.1C153.2 379.1 140.4 381.2 130.4 384.2Z"),
    ((136, 400, 428, 460), ((0, "#C4DAF7"), (1, "#8FB6E8")),
     "M136.2 401C146.7 399.5 152.5 398.2 163 398.2C192.8 398.2 220.8 412 248 425.3C286.9 444.2 310.9 458.3 354 "
     "458.3C381.4 458.3 402.6 454.1 427.6 443.6C394.1 466.6 357.9 478.4 317 478.4C276.8 478.4 249.3 467.4 215 "
     "446C187.6 428.9 166 412.6 136.2 401Z"),
)
_PROMPT = ((15.6, "M337.2 213.4L383 258.6L337.2 303.6"), (14, "M399.9 311.8H456.2"))

_E = ("M1062.1 330C1062.2 327.2 1062.4 324.8 1062.4 322C1062.4 282.6 1041.8 255.4 1002 255.4C964.8 255.4 938.4 "
      "284 938.4 321C938.4 360.7 965 386.9 1004.5 386.9C1026.2 386.9 1046.2 379.2 1058.6 359.7L1034.4 "
      "345.8C1027.1 355.9 1017.4 360.8 1004.5 360.8C985.5 360.8 971.8 348.4 970.7 330ZM971.1 308.1C972.8 291.8 "
      "986.2 280.8 1002.5 280.8C1018.9 280.8 1031.3 291.7 1031.6 308.1Z")
_LETTERS = (
    "M579.2 207.4H717.8V236.9H664.2V383.9H631.2V236.9H579.2Z",
    "M736.1 258.6H768.1V383.9H736.1Z",
    "M887.8 276C878.5 263.5 865 255.4 847.3 255.4C811.9 255.4 788.1 286 788.1 321.1C788.1 356.2 811.9 386.9 847.3 "
    "386.9C865 386.9 878.5 379.2 887.8 366.8V383.9H919.4V205.8H887.8ZM854.3 282.9C833.3 282.9 820.4 300.8 820.4 "
    "321.4C820.4 342.2 833.4 359.9 854.3 359.9C874.8 359.9 888.1 341.8 888.1 321.4C888.1 300.1 876.2 282.9 854.3 "
    "282.9Z",
    "M1082.4 205.8H1114.1V309.6L1161.9 258.6H1201.2L1152.6 310.2L1204 383.9H1165.3L1130.4 331.6L1114.1 "
    "347.5V383.9H1082.4Z",
    "M1515.8 276C1525.1 263.5 1538.6 255.4 1556.3 255.4C1591.7 255.4 1615.5 286 1615.5 321.1C1615.5 356.2 1591.7 "
    "386.9 1556.3 386.9C1538.6 386.9 1525.1 379.2 1515.8 366.8V434.2H1484.2V258.6H1515.8ZM1549.3 282.9C1570.3 "
    "282.9 1583.2 300.8 1583.2 321.4C1583.2 342.2 1570.2 359.9 1549.3 359.9C1528.8 359.9 1515.5 341.8 1515.5 "
    "321.4C1515.5 300.1 1527.4 282.9 1549.3 282.9Z",
    "M1770.6 258.6H1801.6V279.5C1806.6 267.8 1823.2 255.5 1835 255.5C1841.3 255.5 1841.3 255.9 1847.7 "
    "256.4V287C1843.6 286.7 1840.1 285.4 1836 285.4C1816.9 285.4 1802.1 299.1 1802.1 318V383.9H1770.6Z",
)


@lru_cache(maxsize=None)
def svg_path(data: str) -> QPainterPath:
    """Turn absolute M, L, H, V, C and Z path commands into a painter path."""
    path = QPainterPath()
    for op, values in re.findall(r"([MLHVCZ])([^MLHVCZ]*)", data):
        args = [float(value) for value in values.split()]
        here = path.currentPosition()
        if op == "M":
            path.moveTo(*args)
        elif op == "L":
            path.lineTo(*args)
        elif op == "H":
            path.lineTo(args[0], here.y())
        elif op == "V":
            path.lineTo(here.x(), args[0])
        elif op == "C":
            path.cubicTo(*args)
        else:
            path.closeSubpath()
    return path


@lru_cache(maxsize=1)
def _wordmark() -> QPainterPath:
    path = QPainterPath()
    path.setFillRule(Qt.OddEvenFill)
    for letter in _LETTERS:
        path.addPath(svg_path(letter))
    path.addEllipse(QPointF(752, 220), 18.9, 18.9)
    for offset in (0, 264.8, 404, 689.2):
        path.addPath(svg_path(_E).translated(offset, 0))
    return path


def _paint_mark_paths(painter: QPainter) -> None:
    painter.setPen(Qt.NoPen)
    for (x1, y1, x2, y2), stops, data in _MARK:
        gradient = QLinearGradient(x1, y1, x2, y2)
        for position, color in stops:
            gradient.setColorAt(position, QColor(color))
        painter.setBrush(gradient)
        painter.drawPath(svg_path(data))
    painter.setBrush(Qt.NoBrush)
    for width, data in _PROMPT:
        painter.setPen(QPen(QColor(LIGHT), width, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        painter.drawPath(svg_path(data))


def _fit(painter: QPainter, bounds: QRectF, target: QRectF) -> None:
    painter.setRenderHint(QPainter.Antialiasing, True)
    scale = min(target.width() / bounds.width(), target.height() / bounds.height())
    painter.translate(target.center())
    painter.scale(scale, scale)
    painter.translate(-bounds.center())


def paint_logo(painter: QPainter, target: QRectF) -> None:
    """Draw the mark and the wordmark, centred in ``target``."""
    painter.save()
    _fit(painter, LOGO_BOUNDS, target)
    _paint_mark_paths(painter)
    painter.setPen(Qt.NoPen)
    painter.setBrush(QColor(LIGHT))
    painter.drawPath(_wordmark())
    painter.restore()


def paint_app_icon(painter: QPainter, size: float) -> None:
    """Draw the mark on its dark tile, so it shows on light and dark taskbars."""
    painter.save()
    painter.setRenderHint(QPainter.Antialiasing, True)
    background = QLinearGradient(0, 0, size, size)
    background.setColorAt(0, QColor("#0D1117"))
    background.setColorAt(1, QColor("#0B1626"))
    painter.setPen(Qt.NoPen)
    painter.setBrush(background)
    painter.drawRoundedRect(QRectF(0, 0, size, size), size * 0.22, size * 0.22)
    inset = size * (0.06 if size <= 32 else 0.12)
    _fit(painter, MARK_BOUNDS, QRectF(inset, inset, size - 2 * inset, size - 2 * inset))
    _paint_mark_paths(painter)
    painter.restore()


def app_icon_pixmap(size: int) -> QPixmap:
    pixmap = QPixmap(size, size)
    pixmap.fill(Qt.transparent)
    painter = QPainter(pixmap)
    paint_app_icon(painter, size)
    painter.end()
    return pixmap


def brand_icon() -> QIcon:
    """Application icon at common platform sizes."""
    icon = QIcon()
    for size in (16, 24, 32, 48, 64, 128, 256):
        icon.addPixmap(app_icon_pixmap(size))
    return icon


class Logo(QWidget):
    """The full logo, scaled to a fixed width."""

    def __init__(self, width: int, parent: QWidget | None = None):
        super().__init__(parent)
        self.setFixedSize(QSize(width, round(width * LOGO_BOUNDS.height() / LOGO_BOUNDS.width())))
        self.setAccessibleName("Tidekeeper")

    def paintEvent(self, event):  # noqa: N802 - Qt naming
        painter = QPainter(self)
        paint_logo(painter, QRectF(self.rect()))
        painter.end()
