"""Reusable building blocks for the Tidekeeper desktop GUI.

Everything here is presentation-only: no backend calls, no business rules.
``main_window.MainWindow`` composes these into pages.

Component rules
---------------
* ``button`` kinds: ``primary`` (the one main action of a page), ``secondary``
  (default), ``ghost`` (quiet/toggle), ``danger`` (destructive).
* ``Card`` is the only bordered surface. Tables never carry their own border.
* ``SettingRow`` is the only layout for a setting: name, explanation, control.
* Glyphs come from :data:`GLYPHS`, drawn as strokes so they stay sharp at any
  scale and need no image files in the packaged apps.
"""

from __future__ import annotations

from functools import lru_cache
from typing import Iterable, List, Optional, Sequence

from PySide6.QtCore import QEvent, QObject, QPointF, QRect, QRectF, QSize, Qt, Signal
from PySide6.QtGui import QColor, QFont, QIcon, QPainter, QPainterPath, QPen, QPixmap
from PySide6.QtWidgets import (
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSpinBox,
    QStyle,
    QStyledItemDelegate,
    QTableWidget,
    QVBoxLayout,
    QWidget,
)

from .style import KIND_COLORS, STATE_COLORS, TOKENS

PROGRESS_PERCENT_ROLE = Qt.UserRole + 1
PROGRESS_STATE_ROLE = Qt.UserRole + 2
SUBTEXT_ROLE = Qt.UserRole + 3
GLYPH_ROLE = Qt.UserRole + 4

CONTROL_HEIGHT = 34
BUTTON_KINDS = ("primary", "secondary", "ghost", "danger")


# --------------------------------------------------------------------------- #
# Glyphs
# --------------------------------------------------------------------------- #

# Strokes on a 24px grid. M/L/C/Z as in SVG; O = circle (cx cy r),
# R = rounded rectangle (x y w h radius).
GLYPHS = {
    "search": "O 10.5 10.5 6.5 M 15.5 15.5 L 20.5 20.5",
    "link": "M 10.5 8 L 7 8 C 4.8 8 3 9.8 3 12 C 3 14.2 4.8 16 7 16 L 10.5 16 "
            "M 13.5 8 L 17 8 C 19.2 8 21 9.8 21 12 C 21 14.2 19.2 16 17 16 L 13.5 16 M 8.5 12 L 15.5 12",
    "download": "M 12 4 L 12 15 M 7 10.5 L 12 15.5 L 17 10.5 M 4.5 20 L 19.5 20",
    "settings": "M 4 7 L 12.5 7 M 17.5 7 L 20 7 O 15 7 2.5 M 4 17 L 6.5 17 M 11.5 17 L 20 17 O 9 17 2.5",
    "account": "O 12 8 4 M 4 20.5 C 4 16.5 7.5 14.8 12 14.8 C 16.5 14.8 20 16.5 20 20.5",
    "folder": "M 3 18.5 L 3 6 L 9 6 L 11.5 8.5 L 21 8.5 L 21 18.5 Z",
    "update": "O 12 12 9 M 12 16.5 L 12 8 M 8.5 11 L 12 7.5 L 15.5 11",
    "check": "M 5 12.5 L 10 17.5 L 19 7",
    "alert": "M 12 5 L 12 13.5 M 12 18.3 L 12 18.5",
    "pause": "M 9 6 L 9 18 M 15 6 L 15 18",
    "chevron": "M 9.5 5.5 L 16 12 L 9.5 18.5",
    "back": "M 14.5 5.5 L 8 12 L 14.5 18.5",
    "Track": "O 7.5 17.5 2.8 M 10.3 17.5 L 10.3 5.5 L 19 3.8 L 19 15.5 O 16.2 15.5 2.8",
    "Album": "O 12 12 9 O 12 12 2.6",
    "Playlist": "M 4 6 L 20 6 M 4 12 L 20 12 M 4 18 L 13 18",
    "Mix": "M 4 6 L 20 6 M 4 12 L 20 12 M 4 18 L 13 18",
    "Artist": "O 12 8 4 M 4 20.5 C 4 16.5 7.5 14.8 12 14.8 C 16.5 14.8 20 16.5 20 20.5",
    "Video": "R 3 5 18 14 3 M 10 9 L 15 12 L 10 15 Z",
}
GLYPHS["Null"] = GLYPHS["link"]


@lru_cache(maxsize=None)
def _glyph_path(name: str) -> QPainterPath:
    path = QPainterPath()
    tokens = GLYPHS[name].split()
    sizes = {"M": 2, "L": 2, "C": 6, "Z": 0, "O": 3, "R": 5}
    index = 0
    while index < len(tokens):
        op = tokens[index]
        args = [float(value) for value in tokens[index + 1:index + 1 + sizes[op]]]
        index += 1 + sizes[op]
        if op == "M":
            path.moveTo(*args)
        elif op == "L":
            path.lineTo(*args)
        elif op == "C":
            path.cubicTo(*args)
        elif op == "Z":
            path.closeSubpath()
        elif op == "O":
            path.addEllipse(QPointF(args[0], args[1]), args[2], args[2])
        else:
            path.addRoundedRect(QRectF(*args[:4]), args[4], args[4])
    return path


def paint_glyph(painter: QPainter, name: str, rect: QRectF, color, width: float = 1.8) -> None:
    painter.save()
    painter.setRenderHint(QPainter.Antialiasing, True)
    painter.translate(rect.topLeft())
    painter.scale(rect.width() / 24.0, rect.height() / 24.0)
    pen = QPen(QColor(color))
    pen.setWidthF(width)
    pen.setCapStyle(Qt.RoundCap)
    pen.setJoinStyle(Qt.RoundJoin)
    painter.setPen(pen)
    painter.setBrush(Qt.NoBrush)
    painter.drawPath(_glyph_path(name))
    painter.restore()


def glyph_icon(name: str, color: str = TOKENS["text_secondary"], *, checked: str = "",
               disabled: str = TOKENS["disabled"], size: int = 18, gap: int = 0) -> QIcon:
    """A glyph as an icon, with its own colours for checked and disabled buttons.

    ``gap`` adds empty space on the right, because Qt sets icons tight against the text.
    """
    icon = QIcon()
    for tint, mode, state in ((color, QIcon.Normal, QIcon.Off), (checked or color, QIcon.Normal, QIcon.On),
                              (disabled, QIcon.Disabled, QIcon.Off)):
        pixmap = QPixmap((size + gap) * 3, size * 3)
        pixmap.setDevicePixelRatio(3)
        pixmap.fill(Qt.transparent)
        painter = QPainter(pixmap)
        paint_glyph(painter, name, QRectF(0, 0, size, size), tint)
        painter.end()
        icon.addPixmap(pixmap, mode, state)
    return icon


# --------------------------------------------------------------------------- #
# Factories
# --------------------------------------------------------------------------- #

def button(text: str, kind: str = "secondary", *, tooltip: str = "", checkable: bool = False,
           glyph: str = "") -> QPushButton:
    """Create a styled push button. ``kind`` is one of :data:`BUTTON_KINDS`."""
    if kind not in BUTTON_KINDS:
        raise ValueError(f"unknown button kind: {kind}")
    widget = QPushButton(text)
    if kind != "secondary":
        widget.setObjectName(kind.capitalize())
    if glyph:
        color = {"primary": "on_accent", "danger": "danger"}.get(kind, "text_secondary")
        widget.setIcon(glyph_icon(glyph, TOKENS[color], size=16, gap=4 if text else 0))
        widget.setIconSize(QSize(20 if text else 16, 16))
    widget.setCursor(Qt.PointingHandCursor)
    widget.setCheckable(checkable)
    widget.setFixedHeight(CONTROL_HEIGHT)
    if tooltip:
        widget.setToolTip(tooltip)
    return widget


def label(text: str, name: Optional[str] = None, *, wrap: bool = False) -> QLabel:
    widget = QLabel(text)
    widget.setTextFormat(Qt.PlainText)
    if name:
        widget.setObjectName(name)
    if wrap:
        widget.setWordWrap(True)
    return widget


def hint(text: str) -> QLabel:
    return label(text, "Hint", wrap=True)


def dot_icon(color: str, size: int = 8) -> QIcon:
    """A filled circle used for status indicators."""
    pixmap = QPixmap(size * 3, size * 3)
    pixmap.setDevicePixelRatio(3)
    pixmap.fill(Qt.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.Antialiasing, True)
    painter.setPen(Qt.NoPen)
    painter.setBrush(QColor(color))
    painter.drawEllipse(0, 0, size, size)
    painter.end()
    return QIcon(pixmap)


class ElidedLabel(QLabel):
    """One line of plain text that shortens with an ellipsis instead of clipping."""

    def __init__(self, text: str = "", name: str = "", parent: Optional[QWidget] = None):
        super().__init__(text, parent)
        self.setTextFormat(Qt.PlainText)
        self.setObjectName(name)
        self.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)

    def paintEvent(self, event):  # noqa: N802 - Qt naming
        painter = QPainter(self)
        painter.setPen(self.palette().color(self.foregroundRole()))
        text = self.fontMetrics().elidedText(self.text(), Qt.ElideRight, self.width())
        painter.drawText(self.rect(), self.alignment() | Qt.AlignVCenter, text)
        painter.end()


class LogView(QPlainTextEdit):
    """Bounded plain text output; log messages must never become HTML."""

    def append(self, text):
        self.appendPlainText(str(text))


def log_view(placeholder: str) -> LogView:
    view = LogView()
    view.setObjectName("Log")
    view.setReadOnly(True)
    view.document().setMaximumBlockCount(2000)
    view.setPlaceholderText(placeholder)
    view.setLineWrapMode(QPlainTextEdit.NoWrap)
    view.setFrameShape(QFrame.NoFrame)
    return view


def scroll_area(content: QWidget) -> QScrollArea:
    scroll = QScrollArea()
    scroll.setObjectName("Scroll")
    scroll.setWidgetResizable(True)
    scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
    scroll.setFrameShape(QFrame.NoFrame)
    content.setObjectName("ScrollContent")
    scroll.setWidget(content)
    return scroll


def row(*widgets, spacing: int = 8, margins: tuple = (0, 0, 0, 0)) -> QHBoxLayout:
    """Pack widgets horizontally. Use ``None`` for a stretch, ``int`` for spacing."""
    layout = QHBoxLayout()
    layout.setContentsMargins(*margins)
    layout.setSpacing(spacing)
    for widget in widgets:
        if widget is None:
            layout.addStretch(1)
        elif isinstance(widget, int):
            layout.addSpacing(widget)
        else:
            layout.addWidget(widget)
    return layout


def fix_height(*widgets: QWidget, height: int = CONTROL_HEIGHT) -> None:
    for widget in widgets:
        widget.setFixedHeight(height)


# --------------------------------------------------------------------------- #
# Controls
# --------------------------------------------------------------------------- #

class Switch(QCheckBox):
    """A checkbox drawn as an on/off switch, so its state reads at a glance."""

    TRACK = QSize(38, 22)

    def __init__(self, text: str = "", parent: Optional[QWidget] = None):
        super().__init__(text, parent)
        self.setCursor(Qt.PointingHandCursor)
        self.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)

    def sizeHint(self) -> QSize:  # noqa: N802 - Qt naming
        text = self.fontMetrics().horizontalAdvance(self.text()) + 12 if self.text() else 0
        return QSize(self.TRACK.width() + 4 + text, max(self.TRACK.height() + 4, self.fontMetrics().height()))

    minimumSizeHint = sizeHint

    def hitButton(self, pos) -> bool:  # noqa: N802 - Qt naming
        return self.rect().contains(pos)

    def paintEvent(self, event):  # noqa: N802 - Qt naming
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing, True)
        on, enabled = self.isChecked(), self.isEnabled()
        track = QRectF(2, (self.height() - self.TRACK.height()) / 2, self.TRACK.width(), self.TRACK.height())
        fill = "accent" if on else "surface_pressed"
        edge = "text" if self.hasFocus() else ("accent" if on else "muted")
        if not enabled:
            fill, edge = ("accent_soft" if on else "surface"), "border_strong"
        painter.setPen(QPen(QColor(TOKENS[edge]), 1))
        painter.setBrush(QColor(TOKENS[fill]))
        painter.drawRoundedRect(track, track.height() / 2, track.height() / 2)
        knob = track.height() - 8
        left = track.right() - knob - 4 if on else track.left() + 4
        painter.setPen(Qt.NoPen)
        painter.setBrush(QColor(TOKENS["disabled" if not enabled else "on_accent" if on else "text"]))
        painter.drawEllipse(QRectF(left, track.top() + 4, knob, knob))
        if self.text():
            painter.setPen(QColor(TOKENS["text_secondary" if enabled else "disabled"]))
            painter.drawText(self.rect().adjusted(self.TRACK.width() + 12, 0, 0, 0), Qt.AlignVCenter, self.text())
        painter.end()


def _paint_arrow(widget: QWidget, center: QPointF, up: bool = False) -> None:
    painter = QPainter(widget)
    painter.setRenderHint(QPainter.Antialiasing, True)
    painter.setPen(QPen(QColor(TOKENS["muted" if widget.isEnabled() else "disabled"]), 1.6,
                        Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
    rise = -2 if up else 2
    painter.drawPolyline([center + QPointF(-4, -rise), center + QPointF(0, rise), center + QPointF(4, -rise)])
    painter.end()


class ComboBox(QComboBox):
    """Combo box with a visible arrow that ignores stray scrolling."""

    def paintEvent(self, event):  # noqa: N802 - Qt naming
        super().paintEvent(event)
        _paint_arrow(self, QPointF(self.width() - 16, self.height() / 2))

    def wheelEvent(self, event):  # noqa: N802 - Qt naming
        # Scrolling a settings page must not change a setting under the pointer.
        event.ignore()


class _SpinArrows:
    def paintEvent(self, event):  # noqa: N802 - Qt naming
        super().paintEvent(event)
        _paint_arrow(self, QPointF(self.width() - 13, self.height() / 2 - 6), up=True)
        _paint_arrow(self, QPointF(self.width() - 13, self.height() / 2 + 6))

    def wheelEvent(self, event):  # noqa: N802 - Qt naming
        event.ignore()


class SpinBox(_SpinArrows, QSpinBox):
    pass


class DoubleSpinBox(_SpinArrows, QDoubleSpinBox):
    pass


class NavButton(QPushButton):
    """Sidebar destination with an optional count on the right."""

    def __init__(self, text: str, glyph: str, tooltip: str = "", parent: Optional[QWidget] = None):
        super().__init__(text, parent)
        self.setObjectName("Nav")
        self.setCheckable(True)
        self.setCursor(Qt.PointingHandCursor)
        color = TOKENS["accent" if glyph == "update" else "muted"]
        self.setIcon(glyph_icon(glyph, color, checked=TOKENS["accent"], gap=8))
        self.setIconSize(QSize(26, 18))
        self.setToolTip(tooltip)
        self.badge = ""
        self._badge_color = TOKENS["accent"]

    def set_badge(self, text: str, color: str = TOKENS["accent"]) -> None:
        if (text, color) != (self.badge, self._badge_color):
            self.badge, self._badge_color = text, color
            self.setAccessibleDescription(text)
            self.update()

    def paintEvent(self, event):  # noqa: N802 - Qt naming
        super().paintEvent(event)
        if not self.badge:
            return
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing, True)
        width = max(20, painter.fontMetrics().horizontalAdvance(self.badge) + 12)
        pill = QRectF(self.width() - width - 10, self.height() / 2 - 10, width, 20)
        painter.setPen(Qt.NoPen)
        painter.setBrush(QColor(self._badge_color))
        painter.drawRoundedRect(pill, 10, 10)
        painter.setPen(QColor(TOKENS["on_accent"]))
        painter.drawText(pill, Qt.AlignCenter, self.badge)
        painter.end()


class SegmentedControl(QWidget):
    """A row of exclusive pills used for filters and tabs."""

    changed = Signal(int)

    def __init__(self, options: Sequence[str], parent: Optional[QWidget] = None):
        super().__init__(parent)
        self.setSizePolicy(QSizePolicy.Maximum, QSizePolicy.Fixed)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(4)
        self._group = QButtonGroup(self)
        self._group.setExclusive(True)
        self.buttons: List[QPushButton] = []
        for index, text in enumerate(options):
            segment = QPushButton(text)
            segment.setObjectName("Segment")
            segment.setCheckable(True)
            segment.setCursor(Qt.PointingHandCursor)
            segment.setFixedHeight(CONTROL_HEIGHT)
            self._group.addButton(segment, index)
            self.buttons.append(segment)
            layout.addWidget(segment)
        self.buttons[0].setChecked(True)
        self._group.idClicked.connect(self.changed.emit)

    def current_index(self) -> int:
        return self._group.checkedId()

    def set_current_index(self, index: int) -> None:
        if index != self.current_index():
            self.buttons[index].setChecked(True)
            self.changed.emit(index)


# --------------------------------------------------------------------------- #
# Containers
# --------------------------------------------------------------------------- #

class Page(QWidget):
    """One sidebar destination: optional title row, then content."""

    def __init__(self, title: str = "", subtitle: str = "", parent: Optional[QWidget] = None):
        super().__init__(parent)
        self.setObjectName("Page")
        self.body = QVBoxLayout(self)
        self.body.setContentsMargins(24, 20, 24, 16)
        self.body.setSpacing(12)
        self.actions = row()
        if title:
            heading = QVBoxLayout()
            heading.setSpacing(2)
            heading.addWidget(label(title, "PageTitle"))
            if subtitle:
                heading.addWidget(hint(subtitle))
            head = QHBoxLayout()
            head.addLayout(heading, 1)
            head.addLayout(self.actions)
            self.body.addLayout(head)


class Card(QFrame):
    """Bordered surface. ``padded`` cards hold forms; flush cards hold tables."""

    def __init__(self, title: str = "", *, padded: bool = False, parent: Optional[QWidget] = None):
        super().__init__(parent)
        self.setObjectName("Card")
        self.body = QVBoxLayout(self)
        margin = 16 if padded else 1
        self.body.setContentsMargins(margin, margin, margin, margin)
        self.body.setSpacing(10 if padded else 0)
        if title:
            self.body.addWidget(label(title, "CardTitle"))

    def add_footer(self) -> QHBoxLayout:
        bar = QFrame(self)
        bar.setObjectName("CardFooter")
        bar.setFixedHeight(54)
        layout = QHBoxLayout(bar)
        layout.setContentsMargins(16, 0, 10, 0)
        layout.setSpacing(8)
        self.body.addWidget(bar)
        return layout


class SettingRow(QFrame):
    """A setting's name and explanation on the left, its control on the right."""

    def __init__(self, title: str, description, control, parent: Optional[QWidget] = None):
        super().__init__(parent)
        self.setObjectName("SettingRow")
        self._switch = control if isinstance(control, QCheckBox) else None
        layout = QHBoxLayout(self)
        layout.setContentsMargins(16, 9, 16, 9)
        layout.setSpacing(24)
        text = QVBoxLayout()
        text.setSpacing(1)
        name = label(title)
        text.addWidget(name)
        if description:
            text.addWidget(hint(description) if isinstance(description, str) else description)
        layout.addLayout(text, 1)
        if isinstance(control, QWidget):
            name.setBuddy(control)
            control.setAccessibleName(title)
            layout.addWidget(control, 0, Qt.AlignVCenter)
        else:
            layout.addLayout(control)

    def mouseReleaseEvent(self, event):  # noqa: N802 - Qt naming
        # The whole row is the target, not just the small switch.
        if self._switch is not None and event.button() == Qt.LeftButton and self.rect().contains(event.position().toPoint()):
            self._switch.click()
        super().mouseReleaseEvent(event)


class ProgressBar(QWidget):
    """Slim rounded progress bar."""

    def __init__(self, parent: Optional[QWidget] = None):
        super().__init__(parent)
        self.percent = 0
        self._color = TOKENS["accent"]
        self.setFixedHeight(6)

    def set_progress(self, percent: int, color: str = TOKENS["accent"]) -> None:
        self.percent, self._color = max(0, min(100, int(percent))), color
        self.setAccessibleDescription(f"{self.percent}%")
        self.update()

    def paintEvent(self, event):  # noqa: N802 - Qt naming
        painter = QPainter(self)
        _paint_bar(painter, QRectF(self.rect()), self.percent, self._color)
        painter.end()


class StateTile(QWidget):
    """Tinted square with a glyph that sums up what the app is doing."""

    def __init__(self, parent: Optional[QWidget] = None):
        super().__init__(parent)
        self.setFixedSize(44, 44)
        self.state = ("download", TOKENS["muted"])

    def set_state(self, glyph: str, color: str) -> None:
        self.state = (glyph, color)
        self.update()

    def paintEvent(self, event):  # noqa: N802 - Qt naming
        painter = QPainter(self)
        _paint_tile(painter, QRectF(self.rect()), *self.state, radius=10)
        painter.end()


class ActivityBar(QFrame):
    """Bottom strip that is always visible; clicking it opens the downloads."""

    clicked = Signal()

    def __init__(self, parent: Optional[QWidget] = None):
        super().__init__(parent)
        self.setObjectName("ActivityBar")
        self.setFixedHeight(76)
        self.setCursor(Qt.PointingHandCursor)

    def mouseReleaseEvent(self, event):  # noqa: N802 - Qt naming
        if event.button() == Qt.LeftButton and self.rect().contains(event.position().toPoint()):
            self.clicked.emit()
        super().mouseReleaseEvent(event)


class EmptyOverlay(QObject):
    """Centred muted message painted over a table viewport while it is empty."""

    def __init__(self, table: QTableWidget, text: str):
        super().__init__(table)
        self._table = table
        self._label = QLabel(text, table.viewport())
        self._label.setTextFormat(Qt.PlainText)
        self._label.setObjectName("EmptyOverlay")
        self._label.setAlignment(Qt.AlignCenter)
        self._label.setWordWrap(True)
        self._label.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        table.viewport().installEventFilter(self)
        self._reposition()

    def set_text(self, text: str) -> None:
        self._label.setText(text)

    def set_visible(self, visible: bool) -> None:
        self._label.setVisible(visible)
        if visible:
            self._reposition()

    def eventFilter(self, watched, event):  # noqa: N802 - Qt naming
        if event.type() == QEvent.Resize:
            self._reposition()
        return False

    def _reposition(self) -> None:
        viewport = self._table.viewport()
        width = max(200, min(viewport.width() - 48, 420))
        self._label.setFixedWidth(width)
        self._label.adjustSize()
        x = (viewport.width() - self._label.width()) // 2
        y = max(16, (viewport.height() - self._label.height()) // 2 - 8)
        self._label.move(x, y)


# --------------------------------------------------------------------------- #
# Table delegates
# --------------------------------------------------------------------------- #

def _paint_tile(painter: QPainter, rect: QRectF, glyph: str, color: str, radius: float = 7) -> None:
    painter.setRenderHint(QPainter.Antialiasing, True)
    tint = QColor(color)
    tint.setAlpha(38)
    painter.setPen(Qt.NoPen)
    painter.setBrush(tint)
    painter.drawRoundedRect(rect, radius, radius)
    inset = rect.width() * 0.22
    paint_glyph(painter, glyph, rect.adjusted(inset, inset, -inset, -inset), color, 2.0)


def _paint_bar(painter: QPainter, track: QRectF, percent: int, color: str) -> None:
    painter.setRenderHint(QPainter.Antialiasing, True)
    radius = track.height() / 2
    painter.setPen(Qt.NoPen)
    painter.setBrush(QColor(TOKENS["surface_pressed"]))
    painter.drawRoundedRect(track, radius, radius)
    if percent > 0:
        fill = QRectF(track)
        fill.setWidth(max(track.height(), track.width() * percent / 100.0))
        painter.setBrush(QColor(color))
        painter.drawRoundedRect(fill, radius, radius)


def _paint_text(painter: QPainter, rect: QRect, text: str, color: str,
                align=Qt.AlignLeft | Qt.AlignVCenter) -> None:
    painter.setPen(QColor(color))
    painter.drawText(rect, align, painter.fontMetrics().elidedText(text, Qt.ElideRight, rect.width()))


class _Delegate(QStyledItemDelegate):
    """Shared background, padding and painter state for custom table cells."""

    def paint(self, painter: QPainter, option, index):
        painter.save()
        painter.setRenderHint(QPainter.Antialiasing, True)
        painter.setFont(option.font)
        if option.state & QStyle.State_Selected:
            painter.fillRect(option.rect, QColor(TOKENS["accent_soft"]))
        self.draw(painter, option.rect.adjusted(8, 0, -8, 0), option, index)
        painter.restore()

    def draw(self, painter, rect, option, index):
        raise NotImplementedError


class KindDelegate(_Delegate):
    """Coloured glyph tile followed by the type name."""

    def draw(self, painter, rect, option, index):
        kind = str(index.data(GLYPH_ROLE) or "Null")
        tile = QRectF(rect.left(), rect.center().y() - 13, 28, 28)
        _paint_tile(painter, tile, kind, KIND_COLORS.get(kind, TOKENS["muted"]))
        _paint_text(painter, rect.adjusted(38, 0, 0, 0), str(index.data() or ""), TOKENS["text_secondary"])


class TextDelegate(_Delegate):
    """Quiet supporting text, lined up with its column heading."""

    def draw(self, painter, rect, option, index):
        _paint_text(painter, rect, str(index.data() or ""), TOKENS["text_secondary"])


class TitleDelegate(_Delegate):
    """Title with a smaller second line; problems show their reason in red."""

    def draw(self, painter, rect, option, index):
        sub = str(index.data(SUBTEXT_ROLE) or "")
        title = str(index.data() or "")
        if not sub:
            _paint_text(painter, rect, title, TOKENS["text"])
            return
        middle = rect.center().y()
        _paint_text(painter, QRect(rect.left(), middle - 20, rect.width(), 20), title, TOKENS["text"])
        font = QFont(option.font)
        font.setPixelSize(12)
        painter.setFont(font)
        problem = index.data(PROGRESS_STATE_ROLE) == "failed"
        _paint_text(painter, QRect(rect.left(), middle + 1, rect.width(), 18), sub,
                    TOKENS["danger" if problem else "muted"])


class QualityDelegate(_Delegate):
    """Quality as a small outlined pill."""

    def draw(self, painter, rect, option, index):
        text = str(index.data() or "")
        if not text:
            return
        color = QColor(TOKENS["warning" if text.startswith(("Max", "Atmos")) else
                              "accent" if text.startswith("HiFi") else "muted"])
        font = QFont(option.font)
        font.setPixelSize(12)
        painter.setFont(font)
        width = min(rect.width(), painter.fontMetrics().horizontalAdvance(text) + 18)
        pill = QRect(rect.left(), rect.center().y() - 10, width, 22)
        edge = QColor(color)
        edge.setAlpha(110)
        painter.setPen(QPen(edge, 1))
        painter.drawRoundedRect(QRectF(pill).adjusted(0.5, 0.5, -0.5, -0.5), 11, 11)
        _paint_text(painter, pill.adjusted(8, 0, -6, 0), text, color)


class ActionDelegate(_Delegate):
    """One-click row action that lights up under the pointer."""

    def draw(self, painter, rect, option, index):
        glyph = index.data(GLYPH_ROLE)
        if not glyph:
            return
        hover = bool(option.state & QStyle.State_MouseOver)
        center = option.rect.center()
        if hover:
            painter.setPen(Qt.NoPen)
            painter.setBrush(QColor(TOKENS["surface_pressed"]))
            painter.drawRoundedRect(QRectF(center.x() - 15, center.y() - 15, 32, 32), 8, 8)
        paint_glyph(painter, glyph, QRectF(center.x() - 8, center.y() - 8, 18, 18),
                    TOKENS["accent" if hover else "text_secondary"])


class StatusDelegate(_Delegate):
    """State-coloured dot followed by the status text."""

    def draw(self, painter, rect, option, index):
        state = str(index.data(PROGRESS_STATE_ROLE) or "queued")
        color = STATE_COLORS.get(state, TOKENS["muted"])
        painter.setPen(Qt.NoPen)
        painter.setBrush(QColor(color))
        painter.drawEllipse(QRectF(rect.left(), rect.center().y() - 3, 8, 8))
        _paint_text(painter, rect.adjusted(16, 0, 0, 0), str(index.data() or ""),
                    TOKENS["text_secondary"] if state in ("active", "queued") else color)


class QueueProgressDelegate(_Delegate):
    """Slim progress bar with the percentage to its right.

    Reads ``PROGRESS_PERCENT_ROLE`` (0-100) and ``PROGRESS_STATE_ROLE``
    (``"active"``, ``"done"``, ``"failed"``, ``"cancelled"`` or ``"queued"``).
    Rows that have not started stay blank, so moving ones stand out.
    """

    TEXT_WIDTH = 40

    def draw(self, painter, rect, option, index):
        text = str(index.data() or "")
        if not text:
            return
        try:
            percent = max(0, min(100, int(index.data(PROGRESS_PERCENT_ROLE))))
        except (TypeError, ValueError):
            percent = 0
        state = str(index.data(PROGRESS_STATE_ROLE) or "queued")
        track = QRectF(rect.left(), rect.center().y() - 2, rect.width() - self.TEXT_WIDTH - 6, 6)
        _paint_bar(painter, track, percent, STATE_COLORS.get(state, TOKENS["accent"]))
        _paint_text(painter, rect.adjusted(rect.width() - self.TEXT_WIDTH, 0, 0, 0), text,
                    TOKENS["text_secondary"], Qt.AlignRight | Qt.AlignVCenter)


# --------------------------------------------------------------------------- #
# Table helpers
# --------------------------------------------------------------------------- #

def configure_table(table: QTableWidget, headers: Iterable[str], *, row_height: int = 44,
                    stretch_column: int = 1) -> None:
    """Apply the shared look and behaviour to a results/queue table."""
    headers = list(headers)
    table.setColumnCount(len(headers))
    table.setHorizontalHeaderLabels(headers)
    table.verticalHeader().setVisible(False)
    table.verticalHeader().setDefaultSectionSize(row_height)
    table.setShowGrid(False)
    table.setWordWrap(False)
    table.setFrameShape(QFrame.NoFrame)
    table.setEditTriggers(QTableWidget.NoEditTriggers)
    table.setSelectionBehavior(QTableWidget.SelectRows)
    table.setSelectionMode(QTableWidget.ExtendedSelection)
    table.setFocusPolicy(Qt.StrongFocus)
    table.setMouseTracking(True)
    header = table.horizontalHeader()
    header.setHighlightSections(False)
    header.setStretchLastSection(False)
    header.setDefaultAlignment(Qt.AlignLeft | Qt.AlignVCenter)
    header.setSectionResizeMode(QHeaderView.ResizeToContents)
    header.setSectionResizeMode(stretch_column, QHeaderView.Stretch)
    header.setFixedHeight(36)
    # Keep TIDAL's relevance order and the download order until a header is clicked.
    header.setSortIndicator(-1, Qt.AscendingOrder)
    header.setSortIndicatorClearable(True)
    table.setSortingEnabled(True)
    table.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)


def fix_columns(table: QTableWidget, widths: dict) -> None:
    """Set stable initial widths that users can resize without content jitter."""
    header = table.horizontalHeader()
    for column, width in widths.items():
        header.setSectionResizeMode(column, QHeaderView.Interactive)
        table.setColumnWidth(column, width)
