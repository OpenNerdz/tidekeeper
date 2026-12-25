"""Design tokens and the application stylesheet for the Tidekeeper desktop GUI.

Everything visual is derived from ``TOKENS`` so the stylesheet, delegates and
the application palette agree. Object names referenced here are set by the
helpers in :mod:`tidal_dl.gui_app.widgets`.

Scales
------
Type      12 meta / 13 body / 15 headline / 22 page title / 26 code
Spacing   4 / 8 / 12 / 16 / 24
Radius    8 controls / 12 cards
Controls  34px tall, search field 44px, sidebar 196px, activity bar 76px
"""

TOKENS = {
    # Surfaces (deep water -> shallow)
    "bg": "#0a0f14",
    "sidebar": "#0d141b",
    "surface": "#111a23",
    "surface_alt": "#17222d",
    "surface_hover": "#1c2935",
    "surface_pressed": "#243341",
    "border": "#1c2833",
    "border_strong": "#2f4050",
    # Text
    "text": "#eaf1f6",
    "text_secondary": "#b4c2ce",
    "muted": "#8597a8",
    "disabled": "#4f6070",
    # Brand: the teal wave of the logo
    "accent": "#2fd3c2",
    "accent_hover": "#5cebd8",
    "accent_pressed": "#1bb5a8",
    "accent_soft": "#113030",
    "accent_dim": "#1b8f86",
    "on_accent": "#06201b",
    # Semantic
    "success": "#4ccb8f",
    "warning": "#f2b544",
    "warning_soft": "#2b2413",
    "danger": "#f47c75",
    "danger_soft": "#331b1d",
}

FONT_UI = '"Segoe UI", "Inter", "SF Pro Text", "Noto Sans", "Ubuntu", "Cantarell", sans-serif'
FONT_MONO = '"JetBrains Mono", "Cascadia Mono", "SF Mono", "Menlo", "Consolas", "DejaVu Sans Mono", monospace'

STATE_COLORS = {
    "queued": TOKENS["muted"],
    "active": TOKENS["accent"],
    "done": TOKENS["success"],
    "failed": TOKENS["danger"],
    "cancelled": TOKENS["warning"],
}

# One hue per catalog type, so a mixed result list can be scanned by colour.
KIND_COLORS = {
    "Track": "#2fd3c2",
    "Album": "#6aa8ff",
    "Playlist": "#b48cff",
    "Mix": "#b48cff",
    "Artist": "#f2b544",
    "Video": "#ff8fa8",
    "Null": "#8597a8",
}

APP_STYLESHEET = """
* {
    font-family: %(font_ui)s;
    font-size: 13px;
}

QMainWindow, QWidget#Root, QWidget#Page {
    background: %(bg)s;
    color: %(text)s;
}

QToolTip {
    background: %(surface_hover)s;
    color: %(text)s;
    border: 1px solid %(border_strong)s;
    padding: 6px 8px;
}

QLabel { color: %(text)s; background: transparent; }

QLabel#ShutdownNotice {
    color: %(warning)s;
    background: %(warning_soft)s;
    border-bottom: 1px solid %(warning)s;
}

/* ---------------------------------------------------------------- sidebar */

QFrame#Sidebar {
    background: %(sidebar)s;
    border: none;
    border-right: 1px solid %(border)s;
}

QPushButton#Nav {
    background: transparent;
    border: 1px solid transparent;
    border-radius: 8px;
    color: %(text_secondary)s;
    font-weight: 600;
    min-height: 38px;
    padding: 0 12px;
    text-align: left;
}
QPushButton#Nav:hover { background: %(surface)s; color: %(text)s; }
QPushButton#Nav:checked { background: %(surface_hover)s; color: %(text)s; }
QPushButton#Nav[highlight="true"] { color: %(accent)s; }
QPushButton#Nav:focus { border-color: %(accent_dim)s; }

/* ------------------------------------------------------------------ pages */

QLabel#PageTitle { font-size: 22px; font-weight: 700; }
QLabel#CardTitle { font-size: 15px; font-weight: 600; }
QLabel#Headline { font-size: 15px; font-weight: 600; }
QLabel#Meta, QLabel#Hint { color: %(muted)s; font-size: 12px; }
QLabel#EmptyOverlay { color: %(muted)s; font-size: 14px; }
QLabel#Problem {
    color: %(danger)s;
    background: %(danger_soft)s;
    border-top: 1px solid %(border)s;
}

QLabel#Code {
    font-family: %(font_mono)s;
    font-size: 26px;
    font-weight: 700;
    letter-spacing: 3px;
    color: %(accent)s;
    background: %(accent_soft)s;
    border: 1px solid %(accent_dim)s;
    border-radius: 8px;
    padding: 10px 12px;
}

QFrame#Card {
    background: %(surface)s;
    border: 1px solid %(border)s;
    border-radius: 12px;
}
QFrame#CardFooter { border: none; border-top: 1px solid %(border)s; }

QFrame#SettingRow { border: none; border-bottom: 1px solid %(border)s; }
QFrame#SettingRow[last="true"] { border-bottom: none; }

QFrame#Notice {
    background: %(warning_soft)s;
    border: 1px solid #4a3c17;
    border-radius: 10px;
}
QFrame#Notice[good="true"] { background: %(accent_soft)s; border-color: %(accent_dim)s; }

QFrame#ActivityBar {
    background: %(sidebar)s;
    border: none;
    border-top: 1px solid %(border)s;
}

QScrollArea#Scroll, QWidget#ScrollContent { background: transparent; border: none; }

QListWidget#Supporters {
    background: transparent;
    border: none;
    color: %(text_secondary)s;
    outline: 0;
}
QListWidget#Supporters::item { min-height: 26px; padding: 0 8px; border-radius: 6px; }
QListWidget#Supporters::item:hover, QListWidget#Supporters::item:selected {
    background: %(surface_hover)s;
    color: %(text)s;
}

/* ----------------------------------------------------------------- inputs */

QLineEdit, QComboBox, QTextEdit, QPlainTextEdit, QAbstractSpinBox {
    background: %(surface_alt)s;
    border: 1px solid %(border_strong)s;
    border-radius: 8px;
    color: %(text)s;
    placeholder-text-color: %(muted)s;
    min-height: 32px;
    padding: 0 10px;
    selection-background-color: %(accent_dim)s;
    selection-color: %(text)s;
}
QTextEdit, QPlainTextEdit { padding: 10px; }

QLineEdit:hover, QComboBox:hover, QTextEdit:hover, QAbstractSpinBox:hover { border-color: %(muted)s; }
QLineEdit:focus, QComboBox:focus, QTextEdit:focus, QPlainTextEdit:focus, QAbstractSpinBox:focus {
    border-color: %(accent)s;
}
QLineEdit:disabled, QComboBox:disabled, QAbstractSpinBox:disabled, QTextEdit:disabled {
    background: %(surface)s;
    border-color: %(border)s;
    color: %(disabled)s;
}

QLineEdit#SearchField { border-radius: 12px; font-size: 15px; min-height: 42px; }
QLineEdit#Mono, QTextEdit#LinksInput { font-family: %(font_mono)s; font-size: 12px; }

QAbstractSpinBox::up-button, QAbstractSpinBox::down-button {
    background: transparent;
    border: none;
    width: 24px;
}

QPlainTextEdit#Notes {
    background: %(surface_hover)s;
    border: none;
    border-radius: 8px;
    padding: 6px;
    color: %(text_secondary)s;
}

QPlainTextEdit#Log {
    background: transparent;
    border: none;
    border-radius: 0;
    font-family: %(font_mono)s;
    font-size: 12px;
    color: %(text_secondary)s;
}

QComboBox::drop-down { border: none; width: 26px; }
QComboBox QAbstractItemView {
    background: %(surface_alt)s;
    border: 1px solid %(border_strong)s;
    color: %(text)s;
    outline: 0;
    padding: 4px;
    selection-background-color: %(accent_soft)s;
    selection-color: %(text)s;
}
QComboBox QAbstractItemView::item { min-height: 28px; padding: 4px 8px; border-radius: 6px; }
QComboBox QAbstractItemView::item:hover, QComboBox QAbstractItemView::item:selected {
    background: %(accent_soft)s;
    color: %(text)s;
}

/* ---------------------------------------------------------------- buttons */

QPushButton {
    background: %(surface_alt)s;
    border: 1px solid %(border_strong)s;
    border-radius: 8px;
    color: %(text)s;
    min-height: 32px;
    padding: 0 14px;
    font-weight: 600;
}
QPushButton:hover { background: %(surface_hover)s; border-color: %(muted)s; }
QPushButton:pressed { background: %(surface_pressed)s; }
QPushButton:focus { border-color: %(accent)s; }
QPushButton:disabled { background: %(surface)s; border-color: %(border)s; color: %(disabled)s; }

QPushButton#Primary { background: %(accent)s; border-color: %(accent)s; color: %(on_accent)s; }
QPushButton#Primary:hover { background: %(accent_hover)s; border-color: %(accent_hover)s; }
QPushButton#Primary:pressed { background: %(accent_pressed)s; border-color: %(accent_pressed)s; }
QPushButton#Primary:focus { border-color: %(text)s; }
QPushButton#Primary:disabled {
    background: %(surface_alt)s;
    border-color: %(surface_alt)s;
    color: %(disabled)s;
}

QPushButton#Ghost { background: transparent; border-color: transparent; color: %(text_secondary)s; padding: 0 10px; }
QPushButton#Ghost:hover { background: %(surface_hover)s; color: %(text)s; }
QPushButton#Ghost:checked { background: %(surface_hover)s; color: %(text)s; }
QPushButton#Ghost:focus { border-color: %(accent)s; }
QPushButton#Ghost:disabled { color: %(disabled)s; }

QPushButton#Danger { background: transparent; color: %(danger)s; }
QPushButton#Danger:hover { background: %(danger_soft)s; border-color: %(danger)s; }
QPushButton#Danger:disabled { border-color: %(border)s; color: %(disabled)s; }

QPushButton#Segment {
    background: transparent;
    border: 1px solid transparent;
    border-radius: 16px;
    color: %(muted)s;
    padding: 0 14px;
}
QPushButton#Segment:hover { background: %(surface)s; color: %(text)s; }
QPushButton#Segment:checked { background: %(accent_soft)s; border-color: %(accent_dim)s; color: %(accent)s; }
QPushButton#Segment:focus { border-color: %(accent)s; }
QPushButton#Segment:disabled { color: %(disabled)s; }

/* ----------------------------------------------------------------- tables */

QTableWidget {
    background: transparent;
    border: none;
    color: %(text)s;
    selection-background-color: %(accent_soft)s;
    selection-color: %(text)s;
    outline: 0;
}
QTableWidget::item { background: transparent; padding: 0 8px; border: none; }
QTableWidget::item:selected { background: %(accent_soft)s; color: %(text)s; }

QHeaderView { background: transparent; }
QHeaderView::section {
    background: transparent;
    border: none;
    border-bottom: 1px solid %(border)s;
    color: %(muted)s;
    font-size: 12px;
    font-weight: 600;
    padding: 0 8px;
}
QHeaderView::section:hover { color: %(text)s; }

/* -------------------------------------------------------------- scrolling */

QScrollBar:vertical { background: transparent; width: 12px; margin: 3px; }
QScrollBar:horizontal { background: transparent; height: 12px; margin: 3px; }
QScrollBar::handle { background: %(border_strong)s; border-radius: 3px; }
QScrollBar::handle:vertical { min-height: 28px; }
QScrollBar::handle:horizontal { min-width: 28px; }
QScrollBar::handle:hover { background: %(muted)s; }
QScrollBar::add-line, QScrollBar::sub-line, QScrollBar::add-page, QScrollBar::sub-page {
    background: transparent;
    width: 0;
    height: 0;
}

QSplitter::handle { background: %(border)s; }

QMenu {
    background: %(surface_alt)s;
    color: %(text)s;
    border: 1px solid %(border_strong)s;
    padding: 4px;
}
QMenu::item { padding: 6px 14px; border-radius: 6px; }
QMenu::item:selected { background: %(accent_soft)s; }
QMessageBox { background: %(surface)s; }
""" % {**TOKENS, "font_ui": FONT_UI, "font_mono": FONT_MONO}
