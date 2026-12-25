"""Main application window for the Tidekeeper desktop GUI.

Layout
------
::

    +-----------+--------------------------------------------------+
    | Search    |                                                  |
    | Add links |   One page at a time                             |
    | Downloads |                                                  |
    |           |                                                  |
    | Settings  |                                                  |
    | Account   |                                                  |
    +-----------+--------------------------------------------------+
    | Activity: what is happening now   progress   [Start | Cancel] |
    +--------------------------------------------------------------+

The activity bar stays on every page, so progress and problems never depend
on which page is open. Presentation helpers live in
:mod:`tidal_dl.gui_app.widgets`; this module owns behaviour.
"""

from __future__ import annotations

import time
import webbrowser
from collections import Counter
from html import escape
from itertools import chain
from typing import List, Tuple
from urllib.parse import quote

from PySide6.QtCore import QEvent, QItemSelectionModel, Qt, QThreadPool, QTimer
from PySide6.QtGui import QColor, QIcon, QKeySequence, QPalette, QShortcut, QTextCursor
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMessageBox,
    QSizePolicy,
    QSplitter,
    QStackedWidget,
    QTableWidget,
    QTableWidgetItem,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from ..enums import (
    AUDIO_QUALITY_ORDER, AudioQuality, Type, VideoQuality,
    audio_quality_fallbacks, playback_quality_priority,
)
from ..inputs import parse_direct_inputs
from ..settings import SETTINGS
from ..runtime import redact
from ..updater import RELEASES_URL, UpdateError, clean_up, signal_ready
from .backend import (
    SearchItem,
    TidekeeperBackend,
    format_queue_progress,
    queue_progress_percent,
    queue_item,
    queue_identity,
    with_video_only,
)
from .brand import Logo, brand_icon
from .style import APP_STYLESHEET, TOKENS
from .supporters import bundled_supporters
from .updates import UpdateCard
from .widgets import (
    GLYPH_ROLE,
    PROGRESS_PERCENT_ROLE,
    PROGRESS_STATE_ROLE,
    SUBTEXT_ROLE,
    ActionDelegate,
    ActivityBar,
    Card,
    ComboBox,
    DoubleSpinBox,
    ElidedLabel,
    EmptyOverlay,
    KindDelegate,
    NavButton,
    Page,
    ProgressBar,
    QualityDelegate,
    QueueProgressDelegate,
    SegmentedControl,
    SettingRow,
    SpinBox,
    StateTile,
    StatusDelegate,
    Switch,
    TextDelegate,
    TitleDelegate,
    button,
    configure_table,
    dot_icon,
    fix_columns,
    fix_height,
    glyph_icon,
    hint,
    label,
    log_view,
    row,
    scroll_area,
)
from .workers import DownloadWorker, TaskWorker

__all__ = [
    "MainWindow",
    "SCREEN_ORDER",
    "QueueProgressDelegate",
    "PROGRESS_PERCENT_ROLE",
    "configure_application_theme",
    "run_app",
]

SCREEN_ORDER = ("search", "links", "downloads", "settings", "account")
SIDEBAR_WIDTH = 196
RESULT_ACTION_COLUMN = 6
QUEUE_COLUMNS = {0: 150, 3: 120, 4: 220, 5: 140}
QUEUE_COLUMNS_COMPACT = {0: 110, 3: 96, 4: 170, 5: 116}
DEVICE_LOGIN_TEXT = "Sign in to TIDAL"
SEARCH_TYPES = (("All", Type.Null), ("Tracks", Type.Track), ("Albums", Type.Album),
                ("Playlists", Type.Playlist), ("Artists", Type.Artist), ("Videos", Type.Video))
PROBLEM_STATUSES = ("Failed", "Partial", "Interrupted", "Cancelled")
QUEUE_FILTERS = (("All", None), ("To do", ("Queued", "Downloading")), ("Done", ("Done",)),
                 ("Incomplete", PROBLEM_STATUSES))
SETTINGS_TABS = ("General", "Files", "File names", "Speed", "Advanced")

PRIORITY_PRESETS = [
    (" > ".join(item.name for item in audio_quality_fallbacks(AudioQuality.Max)) + " (default)",
     [item.name for item in audio_quality_fallbacks(AudioQuality.Max)]),
    ("Selected quality only", []),
    ("Selected quality, then lower", "__selected__"),
    *[(" > ".join(item.name for item in audio_quality_fallbacks(quality)),
       [item.name for item in audio_quality_fallbacks(quality)])
      for quality in (AudioQuality.Atmos, AudioQuality.HiFi)],
]
SETTING_SWITCHES = (
    ("checkExist", "Skip files you already have", "Existing downloads are left alone."),
    ("saveCovers", "Save cover art", "Put the cover image in the album folder."),
    ("lyricFile", "Save lyrics", "Write a lyrics file next to each track."),
    ("saveAlbumInfo", "Save album info", "Write a text file with the album's details."),
    ("saveAsFlac", "Use the .flac extension", "Save FLAC audio as .flac files."),
    ("usePlaylistFolder", "Give playlists their own folder", "Keep playlist tracks together."),
    ("includeEP", "Include EPs and singles", "Applies when you download a whole artist."),
    ("downloadVideos", "Include videos with albums", "Also fetch the videos that belong to an album."),
    ("saveReceipts", "Save download receipts",
     "A small .tidekeeper.json file lets Tidekeeper check quality and repair missing tags. "
     "When off, skipping only checks that a file exists."),
    ("multiThread", "Download several tracks at once", "Faster for albums and playlists."),
    ("downloadDelay", "Pause between requests", "Gentler on TIDAL, which helps you avoid rate limits."),
    ("adaptiveRateLimit", "Adjust the pause automatically", "Slow down when TIDAL asks, then speed up again."),
    ("showProgress", "Log progress", "Write progress lines to the download log."),
    ("showTrackInfo", "Log track details", "Write stream details to the download log."),
    ("checkForUpdates", "Check for updates", "Ask GitHub once a day whether there is a new version."),
)
NAMING_HINT = (
    "You can use {ArtistName} {AlbumArtistName} {AlbumTitle} {AlbumYear} {TrackNumber} {TrackTitle} "
    "{PlaylistName} {VideoTitle} {StreamQuality} {Codec} {Flag}. "
    "The full list is in docs/filename-templates.md."
)
RESULTS_EMPTY = (
    "Find something to download.\n"
    "Search above, or drop TIDAL links anywhere on this window."
)
QUEUE_EMPTY = "Nothing here yet.\nDownload something from Search or Add links."
QUEUE_STATE = {
    "Done": "done",
    "Failed": "failed",
    "Downloading": "active",
    "Cancelled": "cancelled",
    "Interrupted": "failed",
    "Partial": "failed",
}


class _SortKeyTableWidgetItem(QTableWidgetItem):
    """Keep a display label while sorting by its underlying value."""

    def __init__(self, text: str, sort_key):
        super().__init__(text)
        self.sort_key = sort_key

    def __lt__(self, other):
        if isinstance(other, _SortKeyTableWidgetItem):
            return self.sort_key < other.sort_key
        return super().__lt__(other)


def _duration_sort_key(label: str) -> int:
    """Convert the ``m:ss`` or ``h:mm:ss`` result label to seconds."""
    parts = str(label).split(":")
    if len(parts) not in (2, 3):
        return 0
    try:
        total = 0
        for part in parts:
            total = total * 60 + int(part)
        return total
    except ValueError:
        return 0


class MainWindow(QMainWindow):
    def __init__(self, backend: TidekeeperBackend):
        super().__init__()
        self.backend = backend
        self.thread_pool = QThreadPool.globalInstance()
        self.results: List[SearchItem] = []
        self.result_history: List[Tuple[List[SearchItem], str]] = []
        self.queue: List[SearchItem] = []
        self.active_workers = set()
        self.backend.defer_session_revocation = self._revoke_session
        self.poll_timer = QTimer(self)
        self.poll_timer.timeout.connect(self._poll_device_login)
        self.login_polling = False
        self.login_poll_inflight = False
        self.login_deadline = 0
        self._device_request_inflight = False
        self._device_login_worker = None
        self._account_busy = False
        self.search_in_progress = False
        self.search_worker = None
        self._search_cancel_requested = False
        self.download_in_progress = False
        self.download_worker = None
        self._cancel_requested = False
        self._close_pending = False
        self._login_generation = 0
        self._removed_queue_items = []
        self._saved_settings_values = None
        self._loading_settings = False
        self._supporters_loaded = False
        self._supporters_loaded_at = 0.0
        self._supporters_loading = False

        self._searched = False
        self._login_expired = False
        self._signed_in = False
        self.screen = self._previous_screen = "search"
        # What the current run covers, so overall progress has a fixed meaning.
        self._run_items = None
        self._run_finished = set()
        self._run_requested = set()
        self._run_totals = 0, 0
        self._active_row = 0
        # Set while the updated app opens, and once it has taken over.
        self._handover = None
        self._handed_over = False
        self._handover_timer = QTimer(self)
        self._handover_timer.setInterval(150)
        self._handover_timer.timeout.connect(self._watch_handover)

        self.setWindowTitle("Tidekeeper")
        self.setMinimumSize(980, 640)
        self.resize(1180, 780)
        self.setStyleSheet(APP_STYLESHEET)
        # Links dragged from a browser or list files from a file manager land in Links.
        self.setAcceptDrops(True)
        self._build()
        self.results_table.viewport().installEventFilter(self)
        self.queue_table.viewport().installEventFilter(self)
        # A third click on a header clears the sort, which should bring back the original order.
        self.results_table.horizontalHeader().sortIndicatorChanged.connect(
            lambda section, _order: section < 0 and self.set_search_results(self.results, self.search_status.text()))
        self.queue_table.horizontalHeader().sortIndicatorChanged.connect(
            lambda section, _order: section < 0 and self.refresh_queue_table())
        self._fit_sidebar()
        self._bind_shortcuts()
        self.version_label.setText(f"Version {self.backend.version()}")
        self.refresh_settings()
        self._bind_settings_changes()
        self.refresh_auth_status()
        self.queue = self.backend.load_queue()
        self.refresh_queue_table()
        self.update_action_states()
        self.show_screen("search")

    # ------------------------------------------------------------------ build

    def _build(self):
        root = QWidget()
        root.setObjectName("Root")
        root_layout = QVBoxLayout(root)
        root_layout.setContentsMargins(0, 0, 0, 0)
        root_layout.setSpacing(0)
        self.shutdown_notice = label('', 'ShutdownNotice')
        self.shutdown_notice.setWordWrap(True)
        self.shutdown_notice.setAccessibleName('Closing Tidekeeper')
        self.shutdown_notice.setContentsMargins(12, 8, 12, 8)
        self.shutdown_notice.hide()
        root_layout.addWidget(self.shutdown_notice)

        self.body = QWidget()
        body = QVBoxLayout(self.body)
        body.setContentsMargins(0, 0, 0, 0)
        body.setSpacing(0)
        upper = QHBoxLayout()
        upper.setSpacing(0)
        upper.addWidget(self._build_sidebar())

        content = QVBoxLayout()
        content.setSpacing(0)
        content.addWidget(self._build_notice())
        self.page_stack = QStackedWidget()
        self.pages = {
            "search": self._build_search_page(),
            "links": self._build_links_page(),
            "downloads": self._build_downloads_page(),
            "settings": self._build_settings_page(),
            "account": self._build_account_page(),
        }
        for name in SCREEN_ORDER:
            self.page_stack.addWidget(self.pages[name])
        content.addWidget(self.page_stack, 1)
        upper.addLayout(content, 1)
        body.addLayout(upper, 1)
        body.addWidget(self._build_activity_bar())
        root_layout.addWidget(self.body, 1)
        self.setCentralWidget(root)

    def _build_sidebar(self) -> QFrame:
        sidebar = self.sidebar = QFrame()
        sidebar.setObjectName("Sidebar")
        sidebar.setFixedWidth(SIDEBAR_WIDTH)
        layout = QVBoxLayout(sidebar)
        layout.setContentsMargins(12, 20, 12, 12)
        layout.setSpacing(4)
        layout.addWidget(Logo(158), 0, Qt.AlignHCenter)
        layout.addSpacing(18)
        self.search_toggle = NavButton("Search", "search", "Find music and videos  (Ctrl+F)")
        self.links_toggle = NavButton("Add links", "link", "Paste TIDAL links, IDs or a list file  (Ctrl+L)")
        self.downloads_toggle = NavButton("Downloads", "download", "See progress and manage the queue  (Ctrl+D)")
        self.settings_toggle = NavButton("Settings", "settings", "Quality, folders, names and speed  (Ctrl+,)")
        self.session_toggle = NavButton("Account", "account")
        self.nav = dict(zip(SCREEN_ORDER, (self.search_toggle, self.links_toggle, self.downloads_toggle,
                                           self.settings_toggle, self.session_toggle)))
        for name, widget in self.nav.items():
            if name == "settings":
                layout.addStretch(1)
                self.update_toggle = NavButton("", "update", "See what is new and update")
                self.update_toggle.setCheckable(False)
                self.update_toggle.setProperty("highlight", True)
                self.update_toggle.clicked.connect(self.show_updates)
                self.update_toggle.hide()
                layout.addWidget(self.update_toggle)
            widget.clicked.connect(lambda _checked=False, name=name: self.show_screen(name))
            layout.addWidget(widget)
        return sidebar

    def _fit_sidebar(self):
        """Some systems' fonts are wider than the one the sidebar was designed with."""
        widest = 0
        for text in ("Update available", "Restart to update", "Updating · 100%"):
            self.update_toggle.setText(text)
            self.update_toggle.ensurePolished()
            widest = max(widest, self.update_toggle.sizeHint().width())
        self.update_toggle.setText("")
        margins = self.sidebar.layout().contentsMargins()
        # One more for the border on the sidebar's right edge.
        self.sidebar.setFixedWidth(max(SIDEBAR_WIDTH, widest + margins.left() + margins.right() + 1))

    def _build_notice(self) -> QWidget:
        """One line above the page for the thing that currently blocks the user."""
        self.notice = QWidget()
        outer = QVBoxLayout(self.notice)
        outer.setContentsMargins(24, 16, 24, 0)
        frame = self.notice_frame = QFrame()
        frame.setObjectName("Notice")
        frame.setFixedHeight(50)
        self.notice_text = ElidedLabel()
        self.notice_button = button("Sign in", "primary", tooltip="Sign in with a one-time code.")
        self.notice_button.clicked.connect(self._sign_in_from_notice)
        self.notice_later_button = button("Later", "ghost", tooltip="The update is used next time you open Tidekeeper.")
        self.notice_restart_button = button("Restart now", "primary", tooltip="Reopen Tidekeeper in the new version.")
        self.notice_later_button.clicked.connect(self._dismiss_update_notice)
        self.notice_restart_button.clicked.connect(self.restart_for_update)
        layout = row(self.notice_text, self.notice_later_button, self.notice_restart_button, self.notice_button,
                     margins=(16, 0, 8, 0))
        layout.setStretch(0, 1)
        frame.setLayout(layout)
        outer.addWidget(frame)
        self.notice.hide()
        return self.notice

    def _build_activity_bar(self) -> ActivityBar:
        self.activity_bar = ActivityBar()
        self.activity_bar.setToolTip("Open Downloads")
        self.activity_bar.clicked.connect(self._open_activity)
        self.activity_tile = StateTile()
        self.activity_title = ElidedLabel("", "Headline")
        self.queue_status = label("", "Meta")
        self.queue_status.setTextFormat(Qt.RichText)
        self.queue_status.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self._queue_message = ""
        self.activity_progress = ProgressBar()
        self.activity_progress.setFixedWidth(200)
        self.activity_percent = label("", "Meta")
        self.activity_percent.setMinimumWidth(92)
        self.activity_percent.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        self.cancel_queue_button = button("Cancel", "danger",
                                          tooltip="Stop now. Partial files are kept, so you can resume later.")
        self.start_queue_button = button("Start downloads", "primary", glyph="download",
                                         tooltip="Download everything that is not finished.")
        self.cancel_queue_button.clicked.connect(self.cancel_downloads)
        self.start_queue_button.clicked.connect(self.start_queue_download)

        text = QVBoxLayout()
        text.setSpacing(2)
        text.addStretch(1)
        text.addWidget(self.activity_title)
        text.addWidget(self.queue_status)
        text.addStretch(1)
        layout = QHBoxLayout(self.activity_bar)
        layout.setContentsMargins(20, 0, 24, 0)
        layout.setSpacing(14)
        layout.addWidget(self.activity_tile)
        layout.addLayout(text, 1)
        for widget in (self.activity_percent, self.activity_progress, self.cancel_queue_button,
                       self.start_queue_button):
            layout.addWidget(widget)
        return self.activity_bar

    # ----------------------------------------------------------------- search

    def _build_search_page(self) -> Page:
        page = Page()
        self.search_text = QLineEdit()
        self.search_text.setObjectName("SearchField")
        self.search_text.setAccessibleName('Search TIDAL')
        self.search_text.setPlaceholderText("Search artists, albums, tracks… or paste a TIDAL link")
        self.search_text.setClearButtonEnabled(True)
        self.search_text.addAction(glyph_icon("search", TOKENS["muted"]), QLineEdit.LeadingPosition)
        self.search_button = button("Search", "primary")
        self.search_button.setMinimumWidth(104)
        fix_height(self.search_text, self.search_button, height=44)
        self.search_button.clicked.connect(self.run_search)
        self.search_text.returnPressed.connect(self.run_search)
        self.search_text.textChanged.connect(self.update_search_action)
        search_row = row(self.search_text, self.search_button, spacing=10)
        search_row.setStretch(0, 1)
        page.body.addLayout(search_row)

        self.search_type = SegmentedControl([text for text, _ in SEARCH_TYPES])
        self.search_type.changed.connect(self._search_type_changed)
        self.back_results_button = button("Back", "ghost", glyph="back", tooltip="Return to the previous results.")
        self.back_results_button.clicked.connect(self.show_previous_results)
        self.search_status = ElidedLabel("", "Meta")
        self.search_status.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        bar = row(self.back_results_button, self.search_type, self.search_status)
        bar.setStretch(2, 1)
        page.body.addLayout(bar)

        card = Card()
        self.results_table = QTableWidget(0, 7)
        self.results_table.setAccessibleName('Search results')
        configure_table(self.results_table, ["Type", "Title", "Artists", "Quality", "Time", "ID", ""])
        fix_columns(self.results_table, {0: 116, 2: 170, 3: 110, 4: 64, 5: 96, 6: 52})
        for column, delegate in ((0, KindDelegate), (1, TitleDelegate), (2, TextDelegate), (3, QualityDelegate),
                                 (4, TextDelegate), (5, TextDelegate), (6, ActionDelegate)):
            self.results_table.setItemDelegateForColumn(column, delegate(self.results_table))
        self.results_table.itemSelectionChanged.connect(self.update_result_actions)
        self.results_table.itemDoubleClicked.connect(self.open_result_item)
        self.results_table.cellClicked.connect(self._result_action_clicked)
        self.results_empty = EmptyOverlay(self.results_table, RESULTS_EMPTY)
        card.body.addWidget(self.results_table, 1)

        self.selection_label = ElidedLabel("", "Meta")
        self.artist_tracks_button = button("Browse tracks", "ghost", tooltip="List every track by this artist.")
        self.artist_videos_button = button("Browse videos", "ghost", tooltip="List every video by this artist.")
        self.artist_tracks_button.clicked.connect(self.view_selected_artist_tracks)
        self.artist_videos_button.clicked.connect(self.view_selected_artist_videos)
        self.result_video_only = Switch("Videos only")
        self.result_video_only.setToolTip("Skip audio and take only the videos from the selected rows.")
        self.add_queue_button = button("Add to queue", tooltip="Line up the selected rows for later  (Enter)")
        self.download_now_button = button("Download", "primary", glyph="download",
                                          tooltip="Download the selected rows now.")
        self.add_queue_button.clicked.connect(self.add_selected_to_queue)
        self.download_now_button.clicked.connect(self.download_selected)
        footer = card.add_footer()
        footer.addWidget(self.selection_label, 1)
        for widget in (self.artist_tracks_button, self.artist_videos_button, self.result_video_only,
                       self.add_queue_button, self.download_now_button):
            footer.addWidget(widget)
        page.body.addWidget(card, 1)
        return page

    # ------------------------------------------------------------------ links

    def _build_links_page(self) -> Page:
        page = Page("Add links", "Paste TIDAL links or IDs, one per line. You can also drop links or a list file "
                                 "anywhere on this window.")
        self.direct_text = QTextEdit()
        self.direct_text.setAccessibleName('TIDAL links or list files')
        self.direct_text.setObjectName("LinksInput")
        self.direct_text.setAcceptRichText(False)
        # The window handles drops, so a dropped file becomes its path, not a file:// link.
        self.direct_text.setAcceptDrops(False)
        self.direct_text.setPlaceholderText(
            "https://tidal.com/album/…\nhttps://tidal.com/playlist/…\n70973230\n/path/to/my-list.txt"
        )
        self.direct_video_only = Switch("Videos only")
        self.direct_video_only.setToolTip("Skip audio for artist, album, playlist, mix or file downloads.")
        self.direct_browse_button = button("Choose list file…", glyph="folder",
                                           tooltip="Pick a text file of TIDAL links.")
        self.direct_queue_button = button("Add to queue", tooltip="Line up every link for later.")
        self.direct_download_button = button("Download", "primary", glyph="download",
                                             tooltip="Download every link now.")
        self.direct_browse_button.clicked.connect(self.browse_direct_file)
        self.direct_queue_button.clicked.connect(self.add_direct_to_queue)
        self.direct_download_button.clicked.connect(self.download_direct)
        self.direct_text.textChanged.connect(self.update_direct_actions)
        self.links_status = ElidedLabel("", "Meta")
        page.body.addWidget(self.direct_text, 1)
        actions = row(self.direct_browse_button, self.direct_video_only, self.links_status,
                      self.direct_queue_button, self.direct_download_button, spacing=10)
        actions.setStretch(2, 1)
        page.body.addLayout(actions)
        return page

    # -------------------------------------------------------------- downloads

    def _build_downloads_page(self) -> Page:
        page = Page("Downloads")
        self.retry_failed_button = button("Retry incomplete",
                                          tooltip="Try failed, partial, interrupted and cancelled items again.")
        self.open_downloads_button = button("Open folder", glyph="folder", tooltip="Open the download folder.")
        self.retry_failed_button.clicked.connect(self.retry_failed_downloads)
        self.open_downloads_button.clicked.connect(self.open_download_folder)
        page.actions.addWidget(self.retry_failed_button)
        page.actions.addWidget(self.open_downloads_button)

        self.queue_filter = SegmentedControl([name for name, _ in QUEUE_FILTERS])
        self.queue_filter.changed.connect(self._queue_filter_changed)
        self.undo_queue_button = button("Undo", "ghost", tooltip="Bring back what you just removed  (Ctrl+Z)")
        self.remove_queue_button = button("Remove", "ghost", tooltip="Remove the selected rows  (Delete)")
        self.clear_done_button = button("Clear done", "ghost", tooltip="Remove finished rows and keep the rest.")
        self.clear_queue_button = button("Clear all", "ghost", tooltip="Empty the queue. You can undo this.")
        self.log_toggle = button("Log", "ghost", checkable=True, tooltip="Show detailed download output.")
        self.undo_queue_button.clicked.connect(self.undo_queue_removal)
        self.remove_queue_button.clicked.connect(self.remove_selected_queue_items)
        self.clear_done_button.clicked.connect(self.clear_completed_queue_items)
        self.clear_queue_button.clicked.connect(self.clear_queue)
        self.log_toggle.toggled.connect(self._set_log_visible)
        page.body.addLayout(row(self.queue_filter, None, self.undo_queue_button, self.remove_queue_button,
                                self.clear_done_button, self.clear_queue_button, self.log_toggle, spacing=4))

        card = Card()
        self.queue_table = QTableWidget(0, 6)
        self.queue_table.setAccessibleName('Download queue')
        configure_table(self.queue_table, ["Type", "Title", "Artists", "Quality", "Status", "Progress"],
                        row_height=54)
        fix_columns(self.queue_table, QUEUE_COLUMNS)
        self._queue_compact = False
        # The artist is the second line of the title here, which leaves room for the status.
        self.queue_table.setColumnHidden(2, True)
        for column, delegate in ((0, KindDelegate), (1, TitleDelegate), (3, QualityDelegate),
                                 (4, StatusDelegate), (5, QueueProgressDelegate)):
            self.queue_table.setItemDelegateForColumn(column, delegate(self.queue_table))
        self.queue_table.itemSelectionChanged.connect(self.update_queue_actions)
        self.queue_empty = EmptyOverlay(self.queue_table, QUEUE_EMPTY)

        self.download_log = log_view("Download output appears here while the queue runs.")
        self.download_log.setMinimumHeight(72)
        self.download_log.hide()
        self.queue_splitter = QSplitter(Qt.Vertical)
        self.queue_splitter.setChildrenCollapsible(False)
        self.queue_splitter.setHandleWidth(1)
        self.queue_splitter.addWidget(self.queue_table)
        self.queue_splitter.addWidget(self.download_log)
        self.queue_detail = label("", "Problem", wrap=True)
        self.queue_detail.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.queue_detail.setMaximumHeight(60)
        self.queue_detail.setContentsMargins(16, 8, 16, 8)
        self.queue_detail.hide()
        card.body.addWidget(self.queue_splitter, 1)
        card.body.addWidget(self.queue_detail)
        page.body.addWidget(card, 1)
        return page

    def _set_log_visible(self, visible: bool):
        self.download_log.setVisible(visible)
        if visible:
            total = max(1, self.queue_splitter.height())
            self.queue_splitter.setSizes([int(total * 0.6), int(total * 0.4)])

    # --------------------------------------------------------------- settings

    def _setting_combo(self) -> ComboBox:
        combo = ComboBox()
        combo.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        combo.setFixedWidth(280)
        fix_height(combo)
        return combo

    def _build_settings_page(self) -> Page:
        page = Page("Settings")
        self.settings_tabs = SegmentedControl(SETTINGS_TABS)
        page.body.addLayout(row(self.settings_tabs, None))

        self.download_path = QLineEdit()
        self.download_path.setAccessibleName("Download folder")
        self.download_path.setPlaceholderText("Folder where downloads are written")
        self.download_path.setMinimumWidth(280)
        fix_height(self.download_path)
        self.browse_path_button = button("Browse…", tooltip="Choose a download folder.")
        self.browse_path_button.clicked.connect(self.browse_download_path)

        self.audio_quality = self._setting_combo()
        for item in AUDIO_QUALITY_ORDER:
            self.audio_quality.addItem(item.name, item.name)
        self.priority_preset = self._setting_combo()
        for preset_label, order in PRIORITY_PRESETS:
            self.priority_preset.addItem(preset_label, order)
        self.video_quality = self._setting_combo()
        for item in VideoQuality:
            self.video_quality.addItem(f"{item.value}p", item.name)
        self.priority_preview = hint("")
        self.audio_quality.currentIndexChanged.connect(self._update_priority_preview)
        self.priority_preset.currentIndexChanged.connect(self._update_priority_preview)

        self.checks = {}
        toggles = {}
        for key, title, description in SETTING_SWITCHES:
            self.checks[key] = Switch()
            toggles[key] = (title, description, self.checks[key])

        self.request_interval = DoubleSpinBox()
        self.request_interval.setRange(0.0, 300.0)
        self.request_interval.setSingleStep(0.5)
        self.request_interval.setDecimals(1)
        self.request_interval.setSuffix(" s")
        self.concurrent_tracks = SpinBox()
        self.concurrent_tracks.setRange(1, 8)
        self.segment_workers = SpinBox()
        self.segment_workers.setRange(1, 8)
        for spin in (self.request_interval, self.concurrent_tracks, self.segment_workers):
            spin.setMinimumWidth(110)
            spin.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
            fix_height(spin)
        self.checks["downloadDelay"].toggled.connect(self._update_request_interval_enabled)
        self.checks["multiThread"].toggled.connect(self.concurrent_tracks.setEnabled)
        self.concurrent_tracks.setEnabled(False)

        self.album_format = QLineEdit()
        self.playlist_format = QLineEdit()
        self.track_format = QLineEdit()
        self.video_format = QLineEdit()
        for widget in (self.album_format, self.playlist_format, self.track_format, self.video_format):
            widget.setObjectName("Mono")
            widget.setMinimumWidth(430)
            fix_height(widget)

        self.language = self._setting_combo()
        for index, name in self.backend.language_choices():
            self.language.addItem(name, index)
        self.api_client = self._setting_combo()
        for item in self.backend.api_clients():
            self.api_client.addItem(f'{item["index"]} · {item["platform"]}', item["index"])
            self.api_client.setItemData(
                self.api_client.count() - 1,
                f'{item["index"]} · {item["platform"]} ({item["formats"]})',
                Qt.ToolTipRole,
            )

        sections = (
            (("Download folder", "Where your music and videos are saved.",
              row(self.download_path, self.browse_path_button)),
             ("Audio quality", "The best quality to ask TIDAL for.", self.audio_quality),
             ("If that quality is unavailable", self.priority_preview, self.priority_preset),
             ("Video quality", "The highest video resolution to download.", self.video_quality),
             toggles["checkExist"],
             toggles["checkForUpdates"]),
            tuple(toggles[key] for key in ("saveCovers", "lyricFile", "saveAlbumInfo", "saveAsFlac",
                                           "usePlaylistFolder", "includeEP", "downloadVideos", "saveReceipts")),
            (("Album folder", "", self.album_format),
             ("Playlist folder", "", self.playlist_format),
             ("Track file", "", self.track_format),
             ("Video file", "", self.video_format)),
            (toggles["multiThread"],
             ("Tracks at once", "How many tracks to download side by side.", self.concurrent_tracks),
             ("Parts per track", "How many pieces of one track to fetch at once.", self.segment_workers),
             toggles["downloadDelay"],
             ("Pause length", "The shortest gap between playback requests.", self.request_interval),
             toggles["adaptiveRateLimit"]),
            (("TIDAL client", "Changing this signs you out. Sign in again afterwards.", self.api_client),
             ("Log language", "The language used in download output.", self.language),
             toggles["showProgress"],
             toggles["showTrackInfo"]),
        )
        self.settings_stack = QStackedWidget()
        for index, settings in enumerate(sections):
            content = QWidget()
            layout = QVBoxLayout(content)
            layout.setContentsMargins(0, 0, 8, 0)
            layout.setSpacing(12)
            card = Card()
            for title, description, control in settings:
                line = SettingRow(title, description, control)
                line.setProperty("last", control is settings[-1][2])
                card.body.addWidget(line)
            layout.addWidget(card)
            if SETTINGS_TABS[index] == "File names":
                layout.addWidget(hint(NAMING_HINT))
            layout.addStretch(1)
            self.settings_stack.addWidget(scroll_area(content))
        self.settings_tabs.changed.connect(self.settings_stack.setCurrentIndex)
        page.body.addWidget(self.settings_stack, 1)

        self.settings_status = ElidedLabel("", "Meta")
        self.reload_settings_button = button("Discard changes", "ghost",
                                             tooltip="Go back to the settings saved on disk.")
        self.save_settings_button = button("Save settings", "primary",
                                           tooltip="Keep these settings after a restart.")
        self.reload_settings_button.clicked.connect(self.reload_settings)
        self.save_settings_button.clicked.connect(self.save_settings)
        footer = row(self.settings_status, self.reload_settings_button, self.save_settings_button)
        footer.setStretch(0, 1)
        page.body.addLayout(footer)
        return page

    # ---------------------------------------------------------------- account

    def _build_account_page(self) -> Page:
        page = Page("Account")

        session = self.session_card = Card("TIDAL session", padded=True)
        self.auth_dot = label("")
        self.auth_dot.setFixedSize(10, 10)
        self.auth_label = ElidedLabel("Signed out")
        self.session_meta = label("", "Meta")
        self.refresh_login_button = button("Refresh login", tooltip="Renew the saved login.")
        self.logout_button = button("Log out", "danger", tooltip="Remove the login saved on this computer.")
        self.refresh_login_button.clicked.connect(self.refresh_saved_login)
        self.logout_button.clicked.connect(self.logout)
        status_row = row(self.auth_dot, self.auth_label)
        status_row.setStretch(1, 1)
        session.body.addLayout(status_row)
        session.body.addWidget(self.session_meta)
        session.body.addLayout(row(self.refresh_login_button, self.logout_button, None))

        self.login_card = Card("Sign in", padded=True)
        self.login_card.body.addWidget(hint("Get a one-time code, then approve it on TIDAL's website."))
        self.device_login_button = button(DEVICE_LOGIN_TEXT, "primary")
        self.device_login_button.clicked.connect(self.start_device_login)
        self.login_code_label = label("", "Code")
        self.login_code_label.setAlignment(Qt.AlignCenter)
        self.login_code_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.login_url = QLineEdit()
        self.login_url.setObjectName("Mono")
        self.login_url.setAccessibleName("Sign-in address")
        self.login_url.setReadOnly(True)
        fix_height(self.login_url)
        self.open_login_button = button("Open TIDAL in browser", tooltip="Open the sign-in page.")
        self.open_login_button.clicked.connect(self.open_login_url)
        self.login_challenge = QWidget()
        challenge = QVBoxLayout(self.login_challenge)
        challenge.setContentsMargins(0, 0, 0, 0)
        challenge.setSpacing(8)
        challenge.addWidget(self.login_code_label)
        challenge.addWidget(self.login_url)
        self.login_challenge.hide()
        self.login_card.body.addWidget(self.login_challenge)
        self.login_card.body.addLayout(row(self.open_login_button, self.device_login_button, None))
        self.open_login_button.hide()

        self.token_toggle = button("Use an access token instead", "ghost", checkable=True,
                                   tooltip="For tokens copied from another signed-in client.")
        self.access_token = QLineEdit()
        self.access_token.setAccessibleName('Access token')
        self.access_token.setPlaceholderText("Access token")
        self.refresh_token = QLineEdit()
        self.refresh_token.setAccessibleName('Refresh token')
        self.refresh_token.setPlaceholderText("Refresh token (optional)")
        for widget in (self.access_token, self.refresh_token):
            widget.setEchoMode(QLineEdit.Password)
        fix_height(self.access_token, self.refresh_token)
        self.token_login_button = button("Save token")
        self.token_login_button.clicked.connect(self.login_with_token)
        self.token_form = QWidget()
        token_layout = QVBoxLayout(self.token_form)
        token_layout.setContentsMargins(0, 0, 0, 0)
        token_layout.setSpacing(8)
        token_layout.addWidget(self.access_token)
        token_layout.addWidget(self.refresh_token)
        token_layout.addLayout(row(self.token_login_button, None))
        self.token_form.hide()
        self.token_toggle.toggled.connect(self.token_form.setVisible)
        self.login_card.body.addLayout(row(self.token_toggle, None))
        self.login_card.body.addWidget(self.token_form)

        self.updates = UpdateCard(self.backend, self.start_worker, self._start_account_action,
                                  lambda text: self.account_log.append(redact(text).strip()))
        self.updates.changed.connect(self._update_changed)
        self.updates.restart_requested.connect(self.restart_for_update)

        self.maintenance_card = maintenance = Card("Help", padded=True)
        self.version_label = label("", "Meta")
        maintenance.body.addWidget(self.version_label)
        self.doctor_button = button("Check my setup", tooltip="Test the login, folder, client and local tools.")
        self.doctor_button.clicked.connect(self.run_doctor)
        maintenance.body.addLayout(row(self.doctor_button, None))

        supporters = Card("Supporters", padded=True)
        self.supporters_status = label("", "Meta")
        self.refresh_supporters_button = button("Refresh", "ghost", tooltip="Reload the list from GitHub.")
        self.refresh_supporters_button.clicked.connect(lambda: self.load_supporters(force=True))
        supporters.body.addWidget(hint("People who starred Tidekeeper on GitHub. Thank you!"))
        supporters.body.addLayout(row(self.supporters_status, None, self.refresh_supporters_button))
        self.supporters_list = QListWidget()
        self.supporters_list.setObjectName("Supporters")
        self.supporters_list.setAccessibleName("GitHub supporters")
        self.supporters_list.setMinimumHeight(110)
        self.supporters_list.setUniformItemSizes(True)
        self.supporters_list.itemActivated.connect(self.open_supporter)
        supporters.body.addWidget(self.supporters_list, 1)

        content = QWidget()
        columns = QHBoxLayout(content)
        columns.setContentsMargins(0, 0, 8, 0)
        columns.setSpacing(12)
        for cards in ((session, self.login_card, self.updates, maintenance), (supporters,)):
            column = QVBoxLayout()
            column.setSpacing(12)
            for card in cards:
                column.addWidget(card, 1 if card is supporters else 0)
            if len(cards) > 1:
                column.addStretch(1)
            columns.addLayout(column, 3 if len(cards) > 1 else 2)
        self.account_scroll = scroll_area(content)
        page.body.addWidget(self.account_scroll, 1)

        output = Card()
        self.account_log = log_view("Sign-in, setup check and update messages appear here.")
        self.account_log.setFixedHeight(120)
        output.body.addWidget(self.account_log)
        output.hide()
        self.account_log.textChanged.connect(lambda: output.setVisible(bool(self.account_log.toPlainText())))
        page.body.addWidget(output)
        return page

    # -------------------------------------------------------------- shortcuts

    def _bind_shortcuts(self):
        QShortcut(QKeySequence.Find, self, activated=self._focus_search)
        for keys, name in (("Ctrl+L", "links"), ("Ctrl+D", "downloads"), ("Ctrl+,", "settings")):
            QShortcut(QKeySequence(keys), self, activated=lambda name=name: self.show_screen(name))
        QShortcut(QKeySequence(Qt.Key_Escape), self, activated=self._escape)
        for key in (Qt.Key_Return, Qt.Key_Enter):
            shortcut = QShortcut(QKeySequence(key), self.results_table, activated=self.add_selected_to_queue)
            shortcut.setContext(Qt.WidgetShortcut)
        remove = QShortcut(QKeySequence(Qt.Key_Delete), self.queue_table, activated=self.remove_selected_queue_items)
        remove.setContext(Qt.WidgetShortcut)
        undo = QShortcut(QKeySequence.Undo, self.pages["downloads"], activated=self.undo_queue_removal)
        undo.setContext(Qt.WidgetWithChildrenShortcut)

    def _focus_search(self):
        self.show_screen("search")
        self.search_text.selectAll()

    def _escape(self):
        if self.screen in ("settings", "account"):
            self.show_screen(self._previous_screen)

    # ---------------------------------------------------------------- helpers

    def _table_cell(self, value, item=None) -> QTableWidgetItem:
        cell = QTableWidgetItem(str(value))
        cell.setToolTip(str(value))
        if item is not None:
            cell.setData(Qt.UserRole, item)
        return cell

    def _update_request_interval_enabled(self, enabled: bool):
        self.request_interval.setEnabled(enabled)

    def _row_item(self, table: QTableWidget, row_index: int):
        cell = table.item(row_index, 0)
        if cell is None:
            return None
        return cell.data(Qt.UserRole)

    @staticmethod
    def _selected_rows(table: QTableWidget) -> List[int]:
        """Selected rows the user can see; a filter must not leave hidden targets."""
        rows = {index.row() for index in table.selectionModel().selectedRows()}
        return sorted(index for index in rows if not table.isRowHidden(index))

    @staticmethod
    def _plural(count: int, word: str) -> str:
        return f"{count} {word}{'' if count == 1 else 's'}"

    def show_screen(self, name: str):
        if name not in self.pages:
            return
        if name not in ("settings", "account"):
            self._previous_screen = name
        self.screen = name
        self.page_stack.setCurrentWidget(self.pages[name])
        for key, widget in self.nav.items():
            widget.setChecked(key == name)
        if name == "account":
            self.load_supporters()
        elif name == "search":
            self.search_text.setFocus()
        elif name == "links":
            self.direct_text.setFocus()
        elif name == "downloads":
            self.queue_table.setFocus()
        if name in ("settings", "account"):
            self.pages[name].setFocus()
        self._update_notice()

    def _update_notice(self):
        """Say what is in the way, and offer the fix, before the user hits it."""
        locked = self.screen in ("settings", "account") and (self.download_in_progress or self._account_busy)
        signed_out = not self._signed_in and self.screen != "account"
        if locked:
            self.notice_text.setText("Locked while downloads are running." if self.download_in_progress
                                     else "Locked until the account update finishes.")
        elif signed_out:
            self.notice_text.setText("Sign in to TIDAL to search and download.")
        update_ready = (self.updates.state == "ready" and not self.updates.dismissed
                        and not (locked or signed_out or self.download_in_progress))
        if update_ready:
            self.notice_text.setText(f"Tidekeeper {self.updates.release.version} is ready.")
        if self.notice_frame.property("good") != update_ready:
            self.notice_frame.setProperty("good", update_ready)
            self.notice_frame.style().unpolish(self.notice_frame)
            self.notice_frame.style().polish(self.notice_frame)
        self.notice_button.setVisible(signed_out and not locked)
        self.notice_later_button.setVisible(update_ready)
        self.notice_restart_button.setVisible(update_ready)
        self.notice.setVisible(locked or signed_out or update_ready)

    def _sign_in_from_notice(self):
        self.show_screen("account")
        if not (self.login_polling or self._device_request_inflight):
            self.start_device_login()

    def start_worker(self, worker):
        self.active_workers.add(worker)

        def cleanup():
            self.active_workers.discard(worker)
            try:
                worker.signals.finished.disconnect(cleanup)
            except (RuntimeError, TypeError):
                pass
            if self._close_pending and not self.active_workers:
                QTimer.singleShot(0, self.close)

        worker.signals.finished.connect(cleanup)
        self.thread_pool.start(worker)

    def load_supporters(self, force: bool = False):
        recent = self._supporters_loaded and time.monotonic() - self._supporters_loaded_at < 6 * 60 * 60
        if self._supporters_loading or (recent and not force):
            return
        if not self._supporters_loaded:
            self.set_supporters(bundled_supporters())
        self._supporters_loading = True
        self.supporters_status.setText("Refreshing…")
        self.refresh_supporters_button.setEnabled(False)
        worker = TaskWorker(self.backend.supporters)
        worker.signals.result.connect(self.set_supporters)
        worker.signals.error.connect(self.show_supporters_error)
        worker.signals.finished.connect(self._supporters_finished)
        self.start_worker(worker)

    def set_supporters(self, names: List[str]):
        self.supporters_list.clear()
        for name in names:
            item = QListWidgetItem(f"@{name}")
            item.setData(Qt.UserRole, name)
            item.setToolTip(f"Open {name} on GitHub")
            self.supporters_list.addItem(item)
        self.supporters_status.setText(self._plural(len(names), "supporter"))
        self._supporters_loaded = True
        self._supporters_loaded_at = time.monotonic()

    def show_supporters_error(self, _message: str):
        self.supporters_status.setText("Unavailable")

    def _supporters_finished(self):
        self._supporters_loading = False
        self.refresh_supporters_button.setEnabled(True)

    @staticmethod
    def open_supporter(item: QListWidgetItem):
        name = str(item.data(Qt.UserRole) or "")
        if name:
            webbrowser.open(f"https://github.com/{quote(name, safe='')}")

    # ----------------------------------------------------------------- search

    def run_search(self):
        if self.search_in_progress:
            self.cancel_search()
            return
        text = self.search_text.text().strip()
        kind = SEARCH_TYPES[self.search_type.current_index()][1]
        if not text:
            self.search_status.setText("Type something to search for.")
            return
        self.result_history = []
        self._searched = True
        self._start_search(self.backend.search, text, kind)

    def _search_type_changed(self, _index: int):
        if self._searched and self.search_text.text().strip() and not self.search_in_progress:
            self.run_search()

    def _start_search(self, fn, *args, status_text="Searching…", result_label=None):
        self.search_in_progress = True
        self._search_cancel_requested = False
        self.update_search_action()
        self.update_result_actions()
        self.search_status.setText(status_text)
        self.search_status.setToolTip(status_text)
        worker = TaskWorker(fn, *args)
        self.search_worker = worker
        worker.signals.result.connect(lambda items: self.set_search_results(
            items, result_label(items) if result_label else None
        ) if not self._search_cancel_requested else None)
        worker.signals.error.connect(lambda message: self.show_search_error(message)
                                     if not self._search_cancel_requested else None)
        worker.signals.finished.connect(self._search_finished)
        self.start_worker(worker)

    def cancel_search(self):
        if self.search_worker is not None:
            self._search_cancel_requested = True
            self.search_worker.cancel()
            self.search_status.setText("Cancelling search…")
            self.update_search_action()

    def set_search_results(self, items: List[SearchItem], status_text: str | None = None):
        self.results = items
        # Rows are reused, so an old selection would point at different items.
        self.results_table.clearSelection()
        self.results_table.setSortingEnabled(False)
        self.results_table.setRowCount(len(items))
        for row_index, item in enumerate(items):
            artist = item.kind == Type.Artist
            values = [item.kind.name, item.title, item.artists, item.quality, item.duration, item.identifier, ""]
            for col, value in enumerate(values):
                if col == 4:
                    cell = _SortKeyTableWidgetItem(str(value), _duration_sort_key(value))
                    cell.setToolTip(str(value))
                else:
                    cell = self._table_cell(value, item if col == 0 else None)
                if col == 0:
                    cell.setData(GLYPH_ROLE, item.kind.name)
                elif col == 1:
                    cell.setToolTip('\n'.join(filter(None, [item.title, item.artists, item.duration,
                                                          f'ID: {item.identifier}'])))
                elif col == RESULT_ACTION_COLUMN:
                    cell.setData(GLYPH_ROLE, "chevron" if artist else "download")
                    cell.setToolTip("Browse tracks" if artist else "Download now")
                self.results_table.setItem(row_index, col, cell)
        self.results_table.setSortingEnabled(True)
        self.results_empty.set_text("No results. Try another term or content type.")
        self.results_empty.set_visible(not items)
        self.search_status.setText(status_text or f"{self._plural(len(items), 'result')}")
        self.search_status.setToolTip(self.search_status.text())
        self.update_result_actions()

    def _search_finished(self):
        self.search_in_progress = False
        self.search_worker = None
        if self._search_cancel_requested:
            self.search_status.setText("Search cancelled")
            self.search_status.setToolTip(self.search_status.text())
        self._search_cancel_requested = False
        self.update_search_action()
        self.update_result_actions()

    def show_search_error(self, message: str):
        message = redact(message)
        self.search_status.setText(message)
        self.search_status.setToolTip(message)
        if not self.results:
            self.results_empty.set_text(f"Search failed. {message}")
            self.results_empty.set_visible(True)

    def _load_artist_children(self, item: SearchItem, loader, noun: str):
        self.result_history.append((list(self.results), self.search_status.text()))
        self._start_search(
            loader, item, status_text=f"Loading {noun}s by {item.title}…",
            result_label=lambda items: f"{self._plural(len(items), noun)} by {item.title}",
        )

    def open_result_item(self, cell: QTableWidgetItem):
        item = self._row_item(self.results_table, cell.row())
        if item is None or self.search_in_progress or cell.column() == RESULT_ACTION_COLUMN:
            return
        if item.kind != Type.Artist:
            self.add_selected_to_queue()
            return
        self._load_artist_children(item, self.backend.artist_tracks, "track")

    def _result_action_clicked(self, row_index: int, column: int):
        item = self._row_item(self.results_table, row_index)
        if item is None or column != RESULT_ACTION_COLUMN:
            return
        if item.kind != Type.Artist:
            self._download_items(self.video_mode_items([item], self.result_video_only.isChecked()))
        elif not self.search_in_progress:
            self._load_artist_children(item, self.backend.artist_tracks, "track")

    def _selected_single_artist(self) -> SearchItem | None:
        items = self.selected_result_items()
        if len(items) == 1 and items[0].kind == Type.Artist:
            return items[0]
        self.search_status.setText("Select one artist row first.")
        return None

    def view_selected_artist_tracks(self):
        artist = self._selected_single_artist()
        if artist is not None and not self.search_in_progress:
            self._load_artist_children(artist, self.backend.artist_tracks, "track")

    def view_selected_artist_videos(self):
        artist = self._selected_single_artist()
        if artist is not None and not self.search_in_progress:
            self._load_artist_children(artist, self.backend.artist_videos, "video")

    def show_previous_results(self):
        if not self.result_history or self.search_in_progress:
            return
        items, status = self.result_history.pop()
        self.set_search_results(items, status)

    def selected_result_items(self) -> List[SearchItem]:
        items = []
        for row_index in self._selected_rows(self.results_table):
            item = self._row_item(self.results_table, row_index)
            if item is not None:
                items.append(item)
        return items

    def add_selected_to_queue(self):
        items = self.video_mode_items(self.selected_result_items(), self.result_video_only.isChecked())
        if not items:
            self.search_status.setText("Select one or more rows first.")
            return
        self._enqueue_items(items)
        self.search_status.setText(self._queue_message)
        self.search_status.setToolTip(self._queue_message)

    # ------------------------------------------------------------------ links

    def browse_direct_file(self):
        current = self.direct_text.toPlainText().strip().splitlines()
        start_dir = current[0] if current else ""
        path, _ = QFileDialog.getOpenFileName(self, "URL list", start_dir, "List files (*);;Text files (*.txt)")
        if path:
            self.direct_text.setPlainText(path)

    def direct_items_from_input(self) -> List[SearchItem]:
        try:
            tokens = parse_direct_inputs(self.direct_text.toPlainText())
        except (ValueError, OSError) as error:
            self._set_queue_message(str(error))
            return []
        if not tokens:
            self._set_queue_message("Enter a URL, ID, mix ID, or list file.")
            return []
        video_only = self.direct_video_only.isChecked()
        return [with_video_only(self.backend.direct_item(token), video_only) for token in tokens]

    @staticmethod
    def dropped_inputs(mime) -> List[str]:
        """TIDAL URLs, IDs, or local list files carried by a drag-and-drop payload."""
        values = []
        if mime.hasUrls():
            for url in mime.urls():
                values.append(url.toLocalFile() if url.isLocalFile() else url.toString())
        elif mime.hasText():
            values.extend(mime.text().splitlines())
        return [value.strip() for value in values if value and value.strip()]

    def append_direct_inputs(self, values: List[str]):
        """Stage inputs in Links for review instead of downloading on drop."""
        if not values:
            return
        self.show_screen("links")
        existing = self.direct_text.toPlainText().rstrip()
        self.direct_text.setPlainText("\n".join(filter(None, [existing, *values])))
        self._set_queue_message(f"Added {self._plural(len(values), 'line')} to Links. Review, then add to the queue.")

    def dragEnterEvent(self, event):  # noqa: N802 - Qt naming
        if self.dropped_inputs(event.mimeData()):
            event.acceptProposedAction()
        else:
            event.ignore()

    def dropEvent(self, event):  # noqa: N802 - Qt naming
        values = self.dropped_inputs(event.mimeData())
        if not values:
            event.ignore()
            return
        self.append_direct_inputs(values)
        event.acceptProposedAction()

    def add_direct_to_queue(self):
        self._finish_direct(self._enqueue_items(self.direct_items_from_input()))

    def download_direct(self):
        self._finish_direct(self._download_items(self.direct_items_from_input()))

    def _finish_direct(self, items):
        message = self._queue_message
        if items and self._last_added:
            self.direct_text.clear()
        self.links_status.setText(message)
        self.links_status.setToolTip(message)

    def download_selected(self):
        items = self.video_mode_items(self.selected_result_items(), self.result_video_only.isChecked())
        if not items:
            self.search_status.setText("Select one or more rows first.")
            return
        self._download_items(items)

    def _download_items(self, items):
        """Download now, or right after the running items when a run is active."""
        items = self._enqueue_items(items)
        if items and self.download_in_progress:
            self._run_requested.update(id(item) for item in items)
            self._set_queue_message(f"{self._queue_message} · downloads next")
        elif items:
            self.start_downloads(items)
        return items

    # ------------------------------------------------------------------ queue

    def _enqueue_items(self, items):
        self._last_added = 0
        if not items:
            return []
        existing = {queue_identity(item): item for item in self.queue if item.status != 'Done'}
        resolved = {}
        added = 0
        for item in items:
            key = queue_identity(item)
            if key not in existing:
                existing[key] = item
                self.queue.append(item)
                added += 1
            resolved[key] = existing[key]
        self._last_added = added
        if added:
            self.refresh_queue_table()
        parts = [f"Added {self._plural(added, 'item')}"] if added else []
        if len(items) > added:
            parts.append(f"{len(items) - added} already in the queue")
        self._set_queue_message(" · ".join(parts))
        return list(resolved.values())

    def _queue_kind_label(self, item: SearchItem) -> str:
        kind = "Link" if item.kind == Type.Null else item.kind.name
        if item.video_only and item.kind != Type.Video:
            kind += " · videos"
        return kind

    def _queue_status_text(self, item: SearchItem) -> str:
        status = item.status or "Queued"
        if status == "Downloading" and item.progress_label:
            return f"Downloading {item.progress_label}"
        return status

    def _queue_progress_text(self, item: SearchItem) -> str:
        if item.status == "Done":
            return "100%"
        if item.progress_percent:
            return f"{item.progress_percent}%"
        if item.status == "Downloading":
            return "0%"
        return ""

    @staticmethod
    def _queue_progress_state(item: SearchItem) -> str:
        return QUEUE_STATE.get(item.status or "", "queued")

    def _set_queue_row(self, row_index: int, item: SearchItem):
        # Switching sorting back on re-sorts everything, so leave it alone while unsorted.
        sorting = self.queue_table.isSortingEnabled() and self.queue_table.horizontalHeader().sortIndicatorSection() >= 0
        if sorting:
            self.queue_table.setSortingEnabled(False)
        percent = 100 if item.status == "Done" else int(item.progress_percent or 0)
        values = [
            self._queue_kind_label(item),
            item.title,
            item.artists,
            item.actual_quality or item.quality,
            self._queue_status_text(item),
            self._queue_progress_text(item),
        ]
        for col, value in enumerate(values):
            cell = self.queue_table.item(row_index, col)
            if cell is None:
                cell = (_SortKeyTableWidgetItem(str(value), percent) if col == 5 else
                        self._table_cell(value, item if col == 0 else None))
                self.queue_table.setItem(row_index, col, cell)
            else:
                if col == 5:
                    cell.sort_key = percent
                if cell.text() != str(value):
                    cell.setText(str(value))
                if col == 0 and cell.data(Qt.UserRole) is not item:
                    cell.setData(Qt.UserRole, item)
            cell.setToolTip(str(value))
        state = self._queue_progress_state(item)
        self.queue_table.item(row_index, 0).setData(GLYPH_ROLE, item.kind.name)
        title_cell = self.queue_table.item(row_index, 1)
        title_cell.setData(PROGRESS_STATE_ROLE, state)
        # Show why an item stopped right in its row, without selecting it.
        title_cell.setData(SUBTEXT_ROLE, " ".join(item.status_detail.split()) or item.artists)
        self.queue_table.item(row_index, 4).setData(PROGRESS_STATE_ROLE, state)
        self.queue_table.item(row_index, 4).setToolTip(item.status_detail or self._queue_status_text(item))
        self.queue_table.item(row_index, 1).setToolTip('\n'.join(filter(None, [item.title, item.artists])))
        progress_cell = self.queue_table.item(row_index, 5)
        progress_cell.setData(PROGRESS_STATE_ROLE, state)
        progress_cell.setData(PROGRESS_PERCENT_ROLE, percent)
        quality_cell = self.queue_table.item(row_index, 3)
        if quality_cell is not None:
            quality_cell.setToolTip(
                f"Catalog: {item.quality}\nDownloaded: {item.actual_quality or 'not yet resolved'}"
            )
        if sorting:
            self.queue_table.setSortingEnabled(True)

    def refresh_queue_table(self):
        selected = {id(self._row_item(self.queue_table, index)) for index in self._selected_rows(self.queue_table)}
        self.queue_table.clearSelection()
        self.queue_table.setSortingEnabled(False)
        self.queue_table.setRowCount(len(self.queue))
        for row_index, item in enumerate(self.queue):
            self._set_queue_row(row_index, item)
        self.queue_table.setSortingEnabled(True)
        self._apply_queue_filter()
        self._select_queue_items(selected)
        self._queue_message = ""
        self.update_queue_actions()
        self._save_queue()

    def _select_queue_items(self, selected):
        """Keep the same items selected when their rows have moved."""
        selection = self.queue_table.selectionModel()
        for row_index in range(self.queue_table.rowCount() if selected else 0):
            if id(self._row_item(self.queue_table, row_index)) in selected:
                selection.select(self.queue_table.model().index(row_index, 0),
                                 QItemSelectionModel.Select | QItemSelectionModel.Rows)

    def _save_queue(self):
        try:
            self.backend.save_queue(self.queue)
        except OSError as error:
            self._set_queue_message(f"Unable to save queue: {redact(error)}")

    def _refresh_queue_row(self, item: SearchItem):
        self._draw_queue_item(item)
        if self.queue_filter.current_index():
            self._apply_queue_filter()
        self._update_queue_summary()

    def _draw_queue_item(self, item: SearchItem):
        # Updates arrive many times a second for one row; look there first.
        rows = range(self.queue_table.rowCount())
        for row_index in chain((self._active_row,) if self._active_row in rows else (), rows):
            if self._row_item(self.queue_table, row_index) is item:
                self._active_row = row_index
                self._set_queue_row(row_index, item)
                return

    def _queue_filter_changed(self, _index: int):
        self._apply_queue_filter()
        self.update_queue_actions()

    def _apply_queue_filter(self):
        wanted = QUEUE_FILTERS[self.queue_filter.current_index()][1]
        shown = 0
        for row_index in range(self.queue_table.rowCount()):
            item = self._row_item(self.queue_table, row_index)
            visible = wanted is None or (item.status or "Queued") in wanted
            self.queue_table.setRowHidden(row_index, not visible)
            shown += visible
        self.queue_empty.set_text("Nothing matches this filter." if self.queue else QUEUE_EMPTY)
        self.queue_empty.set_visible(not shown)

    def remove_selected_queue_items(self):
        selected_ids = {id(self._row_item(self.queue_table, index)) for index in self._selected_rows(self.queue_table)}
        self._remove_queue_items(lambda item: id(item) in selected_ids)

    def clear_queue(self):
        self._remove_queue_items(lambda item: True)

    def clear_completed_queue_items(self):
        self._remove_queue_items(lambda item: item.status == 'Done')

    def _remove_queue_items(self, predicate):
        if self.download_in_progress:
            return
        removed = [(index, item) for index, item in enumerate(self.queue) if predicate(item)]
        if not removed:
            return
        self._removed_queue_items = removed
        removed_ids = {id(item) for _, item in removed}
        self.queue = [item for item in self.queue if id(item) not in removed_ids]
        self.refresh_queue_table()
        self._set_queue_message(f"Removed {self._plural(len(removed), 'item')}. Undo is available.")

    def undo_queue_removal(self):
        if self.download_in_progress or not self._removed_queue_items:
            return
        existing = {queue_identity(item) for item in self.queue if item.status != 'Done'}
        restored = 0
        for index, item in self._removed_queue_items:
            key = queue_identity(item)
            if item.status != 'Done' and key in existing:
                continue
            self.queue.insert(min(index, len(self.queue)), item)
            if item.status != 'Done':
                existing.add(key)
            restored += 1
        self._removed_queue_items = []
        self.refresh_queue_table()
        self._set_queue_message(f"Restored {self._plural(restored, 'item')}")

    def pending_queue_items(self) -> List[SearchItem]:
        return [item for item in self.queue if item.status not in ("Done", "Downloading")]

    def _live_queued_items(self) -> List[SearchItem]:
        return [item for item in list(self.queue) if (item.status or "Queued") == "Queued"]

    def failed_queue_items(self) -> List[SearchItem]:
        return [item for item in self.queue if item.status in PROBLEM_STATUSES]

    def start_queue_download(self):
        if self.download_in_progress:
            self._set_queue_message("A download is already running.")
            return
        items = self.pending_queue_items()
        if not items:
            self._set_queue_message("Nothing left to download.")
            return
        self.start_downloads(items)

    def retry_failed_downloads(self):
        if self.download_in_progress:
            self._set_queue_message("A download is already running.")
            return
        items = self.failed_queue_items()
        if not items:
            self._set_queue_message("No incomplete items to retry.")
            return
        self.start_downloads(items)

    def start_downloads(self, items: List[SearchItem]):
        if self.download_in_progress:
            self._set_queue_message("A download is already running.")
            return
        if not items:
            self._set_queue_message("Nothing left to download.")
            return
        if self._account_busy:
            self._set_queue_message('Wait for the account operation to finish before downloading.')
            return
        if self.login_polling or self.login_poll_inflight or self._device_request_inflight:
            self._set_queue_message("Finish or cancel device login before downloading.")
            return
        try:
            self.apply_settings_for_download()
        except (ValueError, RuntimeError, OSError) as error:
            self._set_queue_message(str(error))
            return
        self.download_in_progress = True
        self._cancel_requested = False
        existing_jobs = {id(item) for item in self.queue}
        requested = self._run_requested = set()
        first = {id(item) for item in items}
        self._run_finished = set()

        def added_items():
            live = {id(item) for item in self._live_queued_items()} - existing_jobs
            return [item for item in list(self.queue) if id(item) in live or id(item) in requested]

        self._run_items = lambda: [item for item in self.queue if id(item) in first
                                   or id(item) not in existing_jobs or id(item) in requested]
        self._set_queue_message("")
        self.update_action_states()
        self.download_log.append("Starting downloads")
        worker = DownloadWorker(self.backend, items, more_items=added_items)
        self.download_worker = worker
        worker.signals.log.connect(self.append_download_log)
        worker.signals.item_status.connect(self._set_queue_item_status)
        worker.signals.item_progress.connect(self._set_queue_item_progress)
        worker.signals.item_detail.connect(self._set_queue_item_detail)
        worker.signals.result.connect(self._downloads_completed)
        worker.signals.error.connect(self.show_download_error)
        worker.signals.finished.connect(self._download_finished)
        self.start_worker(worker)

    def _downloads_completed(self, items):
        partial = sum(item.status == 'Partial' for item in items)
        if partial:
            self._set_queue_message(f"Finished; {self._plural(partial, 'item')} needs attention.")
        else:
            self._set_queue_message("")

    def _download_finished(self):
        self.download_in_progress = False
        self.download_worker = None
        # Anything asked for in the last moments of the run still gets downloaded.
        missed = [item for item in self.queue if id(item) in self._run_requested and item.status == "Queued"]
        self._run_requested = set()
        self._run_items = None
        if self._cancel_requested:
            missed = []
            self._cancel_requested = False
            self._set_queue_message("Downloads cancelled")
        self.update_action_states()
        self._save_queue()
        if self._close_pending:
            self.close()
        elif missed:
            self.start_downloads(missed)

    def cancel_downloads(self):
        if self.download_worker is None:
            return
        self._cancel_requested = True
        self.download_worker.cancel()
        self.update_queue_actions()
        self._set_queue_message("Cancelling; partial transfers will be kept for retry.")

    def _set_queue_item_status(self, item, status: str):
        item.status = status
        if status not in ("Queued", "Downloading"):
            self._run_finished.add(id(item))
        if status == "Done":
            item.progress_percent = 100
            item.progress_label = ""
        elif status in ("Failed", "Cancelled", "Queued", "Downloading"):
            item.progress_percent = 0
            item.progress_label = ""
            if status in ("Queued", "Downloading"):
                item.actual_quality = ""
                item.status_detail = ""
        elif status == "Partial":
            item.progress_label = ""
        self._refresh_queue_row(item)
        self._save_queue()
        self.update_queue_actions()

    def _set_queue_item_detail(self, item, detail):
        item.status_detail = redact(detail)[:2000]

    def _set_queue_item_progress(self, item, snapshot: dict):
        item.progress_label = format_queue_progress(snapshot)
        item.progress_percent = queue_progress_percent(snapshot)
        item.actual_quality = snapshot.get("actual_quality", item.actual_quality)
        if item.status == "Downloading":
            self._draw_queue_item(item)
            self._show_run_progress(item)

    def append_download_log(self, text: str):
        scrollbar = self.download_log.verticalScrollBar()
        follow = scrollbar.value() >= scrollbar.maximum()
        previous = scrollbar.value()
        cursor = self.download_log.textCursor()
        cursor.movePosition(QTextCursor.End)
        cursor.insertText(redact(text))
        if follow:
            scrollbar.setValue(scrollbar.maximum())
        else:
            scrollbar.setValue(previous)

    def show_download_error(self, message: str):
        message = redact(message)
        self._set_queue_message(message)
        self.append_download_log(message + '\n')

    # ---------------------------------------------------------- action states

    def update_action_states(self):
        self.update_search_action()
        self.update_direct_actions()
        self.update_result_actions()
        self.update_queue_actions()
        self.pages["settings"].setEnabled(not (self.download_in_progress or self._account_busy
                                              or self.login_polling or self._device_request_inflight))
        # Updates stay available: they download without touching the running app.
        for card in (self.session_card, self.login_card, self.maintenance_card):
            card.setEnabled(not (self.download_in_progress or self._account_busy))
        self.updates.set_downloads_running(self.download_in_progress)
        self._update_notice()

    def eventFilter(self, watched, event):  # noqa: N802 - Qt naming
        if event.type() == QEvent.Resize:
            width = watched.width()
            if watched is self.results_table.viewport():
                self.results_table.setColumnHidden(5, width < 820)
                self.results_table.setColumnHidden(4, width < 680)
            elif watched is self.queue_table.viewport() and (width < 860) != self._queue_compact:
                # Only on crossing the line, so columns the user resized stay put.
                self._queue_compact = not self._queue_compact
                fix_columns(self.queue_table, QUEUE_COLUMNS_COMPACT if self._queue_compact else QUEUE_COLUMNS)
        return super().eventFilter(watched, event)

    def update_search_action(self):
        busy = self.search_in_progress
        self.search_button.setText("Cancel" if busy else "Search")
        self.search_button.setToolTip("Cancel the current search." if busy else "Search TIDAL  (Enter)")
        self.search_button.setEnabled(not self._search_cancel_requested and
                                      (busy or bool(self.search_text.text().strip())))
        self.search_type.setEnabled(not busy)

    def update_direct_actions(self):
        has_input = bool(self.direct_text.toPlainText().strip())
        self.direct_queue_button.setEnabled(has_input)
        self.direct_download_button.setEnabled(has_input)
        if has_input:
            self.links_status.setText("")

    def update_result_actions(self):
        selected = self.selected_result_items()
        has_selection = bool(selected)
        single_artist = len(selected) == 1 and selected[0].kind == Type.Artist
        self.back_results_button.setVisible(bool(self.result_history))
        self.back_results_button.setEnabled(bool(self.result_history) and not self.search_in_progress)
        for widget in (self.artist_tracks_button, self.artist_videos_button):
            widget.setVisible(single_artist)
            widget.setEnabled(single_artist and not self.search_in_progress)
        self.add_queue_button.setEnabled(has_selection)
        self.result_video_only.setEnabled(has_selection)
        self.download_now_button.setEnabled(has_selection)
        self.selection_label.setText(f"{len(selected)} selected" if has_selection else
                                     "Select rows to download them together" if self.results else "")

    def video_mode_items(self, items: List[SearchItem], video_only: bool) -> List[SearchItem]:
        return [queue_item(item, video_only) for item in items]

    def _set_queue_message(self, text: str):
        self._queue_message = text
        self._update_queue_summary()

    def _update_queue_summary(self):
        counts = Counter(item.status or "Queued" for item in self.queue)
        parts = []
        for status, word, color in (
            ("Downloading", "downloading", TOKENS["accent"]),
            ("Queued", "queued", None),
            ("Done", "done", TOKENS["success"]),
            ("Failed", "failed", TOKENS["danger"]),
            ("Partial", "partial", TOKENS["warning"]),
            ("Cancelled", "cancelled", None),
            ("Interrupted", "interrupted", None),
        ):
            count = counts[status]
            if count:
                text = f"{count} {word}"
                parts.append(f'<span style="color:{color}">{text}</span>' if color else text)
        if self._queue_message:
            parts.append(f'<span style="color:{TOKENS["text_secondary"]}">{escape(self._queue_message)}</span>')
        self._update_activity(counts)
        self.queue_status.setText("&nbsp;·&nbsp;".join(parts)
                                  or ("You can keep using Tidekeeper." if self._activity_page == "account" else
                                      "Search for something, or add links, to get started."))
        self.queue_status.setToolTip(' · '.join(f'{count} {status.lower()}' for status, count in counts.items())
                                     + ('\n' + self._queue_message if self._queue_message else ''))

    def _run_progress(self):
        """Finished count, total and overall percent for the current run."""
        items = self._run_items() if self._run_items else self.queue
        percents = [100 if id(item) in self._run_finished else
                    item.progress_percent if item.status == "Downloading" else 0 for item in items]
        finished = sum(id(item) in self._run_finished for item in items)
        self._run_totals = finished, len(items)
        return finished, len(items), int(sum(percents) / len(percents)) if percents else 0

    def _show_run_progress(self, active: SearchItem):
        """Move the overall bar without counting the whole queue again."""
        finished, total = self._run_totals
        if self.download_in_progress and total:
            self._show_run_percent(finished, total, int((finished * 100 + active.progress_percent) / total))

    def _show_run_percent(self, finished: int, total: int, percent: int):
        self.activity_percent.setText(f"{finished} of {total} · {percent}%")
        self.activity_progress.set_progress(percent)
        self.setWindowTitle(f"{percent}% · Tidekeeper")

    def _update_activity(self, counts):
        """Sum up what is happening for the activity bar and the sidebar."""
        problems = sum(counts[status] for status in PROBLEM_STATUSES)
        waiting = counts["Queued"] + counts["Downloading"]
        running = self.download_in_progress
        updating = not running and self.updates.state in ("downloading", "installing")
        self._activity_page = "account" if updating else "downloads"
        self.activity_bar.setToolTip("See the update" if updating else "Open Downloads")
        if running:
            active = next((item for item in self.queue if item.status == "Downloading"), None)
            title = ("Cancelling…" if self._cancel_requested else
                     f"Downloading {active.title}" if active else "Starting downloads…")
            glyph, color = "download", TOKENS["accent"]
        elif updating:
            title = ("Downloading" if self.updates.state == "downloading" else "Installing") + \
                f" Tidekeeper {self.updates.release.version}"
            glyph, color = "update", TOKENS["accent"]
        elif waiting:
            title, glyph, color = f"{self._plural(waiting, 'item')} ready to download", "download", TOKENS["accent"]
        elif problems:
            title = f"{self._plural(problems, 'item')} did not finish"
            glyph, color = "alert", TOKENS["danger"]
        elif counts["Done"]:
            title, glyph, color = "All downloads finished", "check", TOKENS["success"]
        else:
            title, glyph, color = "Nothing to download yet", "download", TOKENS["muted"]
        self.activity_title.setText(title)
        self.activity_tile.set_state(glyph, color)
        measured = running or (updating and self.updates.state == "downloading")
        self.activity_percent.setVisible(measured)
        self.activity_progress.setVisible(measured)
        if running:
            self._show_run_percent(*self._run_progress())
        else:
            self.setWindowTitle("Tidekeeper")
            if measured:
                self.activity_percent.setText(f"{self.updates.percent}%")
                self.activity_progress.set_progress(self.updates.percent)
        pending = waiting or problems
        self.downloads_toggle.set_badge(str(pending) if pending else "",
                                        TOKENS["accent"] if waiting else TOKENS["danger"])
        totals = (len(self.queue), waiting, counts["Done"], problems)
        for segment, (name, _), count in zip(self.queue_filter.buttons, QUEUE_FILTERS, totals):
            segment.setText(f"{name}  {count}" if count else name)

    def update_queue_actions(self):
        has_queue = bool(self.queue)
        selected = self._selected_rows(self.queue_table)
        has_selection = bool(selected)
        has_done = any(item.status == 'Done' for item in self.queue)
        has_failed = bool(self.failed_queue_items())
        has_pending = bool(self.pending_queue_items())
        self.remove_queue_button.setEnabled(has_selection and not self.download_in_progress)
        idle = not self.download_in_progress
        self.remove_queue_button.setVisible(has_selection and idle)
        self.clear_done_button.setVisible(has_done and idle)
        self.clear_queue_button.setVisible(has_queue and idle)
        self.clear_queue_button.setEnabled(has_queue and not self.download_in_progress)
        self.clear_done_button.setEnabled(has_done and not self.download_in_progress)
        self.undo_queue_button.setVisible(bool(self._removed_queue_items) and idle)
        self.undo_queue_button.setEnabled(bool(self._removed_queue_items) and not self.download_in_progress)
        self.retry_failed_button.setEnabled(has_failed and not self.download_in_progress)
        self.retry_failed_button.setVisible(has_failed and idle)
        self.cancel_queue_button.setEnabled(self.download_in_progress and not self._cancel_requested)
        self.cancel_queue_button.setVisible(self.download_in_progress)
        self.start_queue_button.setEnabled(has_pending and not self.download_in_progress)
        self.start_queue_button.setVisible(has_pending and not self.download_in_progress)
        self.start_queue_button.setText('Resume' if has_pending and not self._live_queued_items() else 'Start downloads')
        item = self._row_item(self.queue_table, selected[0]) if len(selected) == 1 else None
        detail = item.status_detail if item is not None else ''
        self.queue_detail.setText(detail)
        self.queue_detail.setToolTip(detail)
        self.queue_detail.setVisible(bool(detail))
        self._update_queue_summary()

    # --------------------------------------------------------------- settings

    def refresh_settings(self):
        self._loading_settings = True
        self.download_path.setText(SETTINGS.downloadPath)
        quality = SETTINGS.audioQuality
        self.audio_quality.setCurrentText((AudioQuality.Max if quality == AudioQuality.Master else quality).name)
        self.video_quality.setCurrentIndex(self.video_quality.findData(SETTINGS.videoQuality.name))
        priority = SETTINGS.getAudioQualityPriority(SETTINGS.audioQualityPriority)
        if not priority and quality == AudioQuality.Master:
            priority = [quality]
        priority = playback_quality_priority(priority)
        self.set_priority_preset([item.name for item in priority])
        index = self.language.findData(SETTINGS.language)
        self.language.setCurrentIndex(index if index >= 0 else 0)
        client_index = self.api_client.findData(SETTINGS.apiKeyIndex)
        self.api_client.setCurrentIndex(client_index if client_index >= 0 else 0)
        for key, checkbox in self.checks.items():
            checkbox.setChecked(bool(getattr(SETTINGS, key)))
        self.request_interval.setValue(max(0.0, float(SETTINGS.requestIntervalSeconds or 0.0)))
        self.concurrent_tracks.setValue(SETTINGS.concurrentTracks)
        self.segment_workers.setValue(SETTINGS.segmentsPerTrack)
        self._update_request_interval_enabled(self.checks["downloadDelay"].isChecked())
        self.album_format.setText(SETTINGS.albumFolderFormat)
        self.playlist_format.setText(SETTINGS.playlistFolderFormat)
        self.track_format.setText(SETTINGS.trackFileFormat)
        self.video_format.setText(SETTINGS.videoFileFormat)
        self._saved_settings_values = self.collect_settings_values()
        self._loading_settings = False
        self._update_settings_dirty()

    def _bind_settings_changes(self):
        for widget in (self.download_path, self.album_format, self.playlist_format, self.track_format, self.video_format):
            widget.textChanged.connect(self._update_settings_dirty)
        for widget in (self.audio_quality, self.priority_preset, self.video_quality, self.language, self.api_client):
            widget.currentIndexChanged.connect(self._update_settings_dirty)
        for widget in self.checks.values():
            widget.toggled.connect(self._update_settings_dirty)
        self.request_interval.valueChanged.connect(self._update_settings_dirty)
        self.concurrent_tracks.valueChanged.connect(self._update_settings_dirty)
        self.segment_workers.valueChanged.connect(self._update_settings_dirty)

    def _update_settings_dirty(self):
        if self._loading_settings or self._saved_settings_values is None:
            return
        values = self.collect_settings_values()
        dirty = values != self._saved_settings_values
        self.save_settings_button.setEnabled(dirty)
        self.settings_toggle.setText('Settings •' if dirty else 'Settings')
        self.reload_settings_button.setText('Discard changes' if dirty else 'Reload')
        if dirty:
            client_changed = values['apiKeyIndex'] != self._saved_settings_values['apiKeyIndex']
            self.settings_status.setText('Unsaved changes')
            self.settings_status.setToolTip('Save and sign in again to use the changed client.' if client_changed
                                           else 'These changes apply to the next run. Save to keep them after restarting.')
        else:
            self.settings_status.setText('Saved settings')
            self.settings_status.setToolTip('The controls match your saved settings.')

    def browse_download_path(self):
        path = QFileDialog.getExistingDirectory(self, "Download folder", self.download_path.text())
        if path:
            self.download_path.setText(path)

    def open_download_folder(self):
        path = self.download_path.text().strip() or SETTINGS.downloadPath
        try:
            opened = self.backend.open_download_folder(path)
        except OSError as exc:
            self.settings_status.setText(str(exc))
            QMessageBox.warning(self, "Open folder failed", str(exc))
            return
        self.settings_status.setText(f"Opened {opened}")
        self._set_queue_message(f"Opened {opened}")

    def selected_priority_order(self) -> List[str]:
        data = self.priority_preset.currentData()
        if data == "__selected__":
            return self.selected_quality_then_lower()
        if isinstance(data, list):
            selected = self.audio_quality.currentData()
            return [selected] + [name for name in data if name != selected] if data else []
        return []

    def _update_priority_preview(self):
        order = self.selected_priority_order() or [self.audio_quality.currentData()]
        self.priority_preview.setText("Tries " + ", then ".join(name for name in order if name) + ".")
        self.priority_preset.setToolTip(self.priority_preview.text())

    def selected_quality_then_lower(self) -> List[str]:
        selected = AudioQuality[self.audio_quality.currentData()]
        return [item.name for item in audio_quality_fallbacks(selected)]

    def set_priority_preset(self, order: List[str]):
        self.remove_custom_priority_preset()
        if not order:
            for index in range(self.priority_preset.count()):
                if self.priority_preset.itemData(index) == []:
                    self.priority_preset.setCurrentIndex(index)
                    return
            self.priority_preset.setCurrentIndex(0)
            return

        selected_order = self.selected_quality_then_lower()
        for index in range(self.priority_preset.count()):
            data = self.priority_preset.itemData(index)
            if data == order or (data == "__selected__" and selected_order == order):
                self.priority_preset.setCurrentIndex(index)
                return

        text = "Custom saved: " + " > ".join(order)
        self.priority_preset.addItem(text, order)
        self.priority_preset.setCurrentIndex(self.priority_preset.count() - 1)

    def remove_custom_priority_preset(self):
        for index in range(self.priority_preset.count() - 1, -1, -1):
            if self.priority_preset.itemText(index).startswith("Custom saved: "):
                self.priority_preset.removeItem(index)

    def collect_settings_values(self) -> dict:
        values = {
            "downloadPath": self.download_path.text().strip(),
            "audioQuality": self.audio_quality.currentData(),
            "videoQuality": self.video_quality.currentData(),
            "audioQualityPriority": self.selected_priority_order(),
            "albumFolderFormat": self.album_format.text(),
            "playlistFolderFormat": self.playlist_format.text(),
            "trackFileFormat": self.track_format.text(),
            "videoFileFormat": self.video_format.text(),
            "language": self.language.currentData(),
            "apiKeyIndex": self.api_client.currentData(),
        }
        values.update({key: checkbox.isChecked() for key, checkbox in self.checks.items()})
        values["requestIntervalSeconds"] = float(self.request_interval.value())
        values["concurrentTracks"] = int(self.concurrent_tracks.value())
        values["segmentsPerTrack"] = int(self.segment_workers.value())
        return values

    def apply_settings_for_download(self):
        """Honor unsaved quality for this run without saving or logging out."""
        self.backend.apply_download_settings(self.collect_settings_values())

    def save_settings(self):
        try:
            result = self.backend.save_settings(self.collect_settings_values()) or {}
        except (ValueError, RuntimeError, OSError) as error:
            self.settings_status.setText(redact(error))
            self.settings_status.setToolTip(self.settings_status.text())
            return
        self.refresh_settings()
        if result.get("reauth_required"):
            self.refresh_auth_status()
            self.settings_status.setText("Saved. Sign in again: the client changed.")
        else:
            self.settings_status.setText("Saved")

    def reload_settings(self):
        try:
            result = self.backend.reload_settings()
        except (ValueError, RuntimeError, OSError) as error:
            self.settings_status.setText(redact(error))
            self.settings_status.setToolTip(self.settings_status.text())
            return
        self.refresh_settings()
        self.refresh_auth_status()
        if result.get("reauth_required"):
            self.settings_status.setText("Reloaded. Sign in again: the client changed.")
        else:
            self.settings_status.setText("Reloaded from disk")

    # ---------------------------------------------------------------- account

    def refresh_auth_status(self):
        status = self.backend.auth_status()
        signed_in = bool(getattr(status, "has_token", False))
        color = TOKENS["success"] if signed_in else TOKENS["muted"]
        self.auth_dot.setPixmap(dot_icon(color, 10).pixmap(10, 10))
        self.auth_label.setText(status.label)
        meta = f"{status.country_code or 'Unknown region'} · {status.expiry_summary}" if signed_in else ""
        self.session_meta.setText(meta)
        self.session_meta.setVisible(bool(meta))
        self._signed_in = signed_in
        self.session_toggle.setText("Account" if signed_in else "Sign in")
        self.session_toggle.setToolTip(f"{status.label}\n{meta}" if signed_in else "Sign in to search and download.")
        self.session_toggle.set_badge("" if signed_in else "!", TOKENS["warning"])
        self._login_expired = signed_in and getattr(status, "expires_label", "") == "Expired"
        self._update_login_card()
        self._update_notice()
        self.logout_button.setEnabled(signed_in)
        self.refresh_login_button.setEnabled(signed_in)

    def _update_login_card(self):
        """Offer sign-in only when it is useful, or already under way."""
        self.session_card.setVisible(self._signed_in)
        self.login_card.setVisible(not self._signed_in or self._login_expired or self.login_polling
                                   or self._device_request_inflight)

    def on_auth_result(self, status):
        """Refresh the account panel after a login/refresh worker succeeds."""
        self.refresh_auth_status()
        self.account_log.append(status.label)

    def refresh_saved_login(self):
        if self._account_busy:
            return
        self.refresh_login_button.setEnabled(False)
        self.account_log.append("Refreshing saved login…")
        worker = TaskWorker(self.backend.refresh_saved_login)
        worker.signals.result.connect(self.on_auth_result)
        worker.signals.error.connect(self.account_log.append)
        self._start_account_action(worker)

    def _start_account_action(self, worker):
        if self.login_polling or self._device_request_inflight:
            self._cancel_device_login()
        self._account_busy = True
        self.update_action_states()
        worker.signals.finished.connect(self._account_action_finished)
        self.start_worker(worker)

    def _account_action_finished(self):
        self._account_busy = False
        self.token_login_button.setEnabled(True)
        self.refresh_auth_status()
        self.update_action_states()

    def start_device_login(self):
        if self._account_busy:
            return
        if self.login_polling or self._device_request_inflight:
            self._cancel_device_login()
            return
        self._login_generation += 1
        generation = self._login_generation
        self._device_request_inflight = True
        self.device_login_button.setText('Cancel login')
        self.update_action_states()
        self.account_log.append("Requesting device login…")
        worker = TaskWorker(self.backend.start_device_login)
        self._device_login_worker = worker
        worker.signals.result.connect(lambda result: self._device_login_started(result) if generation == self._login_generation else None)
        worker.signals.error.connect(lambda error: self._device_login_error(error) if generation == self._login_generation else None)
        worker.signals.finished.connect(lambda: self._device_request_finished(generation))
        self.start_worker(worker)

    def _device_request_finished(self, generation):
        if generation != self._login_generation:
            return
        self._device_request_inflight = False
        self._device_login_worker = None
        self.update_action_states()

    def _cancel_device_login(self):
        if self._device_login_worker is not None:
            self._device_login_worker.cancel()
        self.backend.cancel_device_login()
        self._stop_device_login('Login cancelled.')

    def _show_login_challenge(self, url: str, code: str):
        self.login_url.setText(url)
        self.login_code_label.setText(code)
        self.login_code_label.setVisible(bool(code))
        self.login_challenge.setVisible(bool(url))
        self.open_login_button.setVisible(bool(url))

    def _device_login_started(self, challenge):
        code = getattr(challenge, "user_code", "") or ""
        self._show_login_challenge(challenge.url, code)
        self.account_log.append(f"Open {challenge.url}")
        self.account_log.append(f"Code: {challenge.user_code}")
        self.login_polling = True
        self.device_login_button.setText('Cancel login')
        self.login_poll_inflight = False
        self.login_deadline = time.monotonic() + max(1, int(challenge.expires_in or 0))
        self.poll_timer.start(max(1, challenge.interval) * 1000)
        self.update_action_states()

    def _stop_device_login(self, message: str):
        self._login_generation += 1
        self.poll_timer.stop()
        self.login_polling = False
        self.login_poll_inflight = False
        self.login_deadline = 0
        self._device_request_inflight = False
        self._device_login_worker = None
        self.device_login_button.setEnabled(True)
        self.device_login_button.setText(DEVICE_LOGIN_TEXT)
        self.login_challenge.hide()
        self.open_login_button.hide()
        if message:
            self.account_log.append(message)
        self._update_login_card()
        self.update_action_states()

    def _device_login_error(self, message: str):
        self._stop_device_login(message)

    def _poll_device_login(self):
        if not self.login_polling or self.login_poll_inflight:
            return
        if self.login_deadline and time.monotonic() >= self.login_deadline:
            self._stop_device_login("Login code expired. Start login again.")
            return
        self.login_poll_inflight = True
        worker = TaskWorker(self.backend.poll_device_login)
        generation = self._login_generation
        worker.signals.result.connect(lambda status: self._device_login_polled(status)
                                      if generation == self._login_generation else None)
        worker.signals.error.connect(lambda error: self._device_login_poll_error(error)
                                     if generation == self._login_generation else None)
        worker.signals.finished.connect(lambda: self._device_login_poll_finished()
                                        if generation == self._login_generation else None)
        self.start_worker(worker)

    def _device_login_polled(self, status):
        if not self.login_polling:
            return
        self.refresh_auth_status()
        if getattr(status, "fresh_login", False):
            self._stop_device_login("Login complete.")
        elif getattr(status, 'poll_interval', 0):
            self.poll_timer.setInterval(max(1, status.poll_interval) * 1000)

    def _device_login_poll_error(self, message: str):
        lowered = (message or "").lower()
        if "expired" in lowered or "denied" in lowered:
            self._stop_device_login(message)
            return
        self.account_log.append(message)

    def _device_login_poll_finished(self):
        self.login_poll_inflight = False

    def open_login_url(self):
        if self.login_url.text():
            webbrowser.open(self.login_url.text())

    def logout(self):
        self._stop_device_login("")
        self.login_url.clear()
        self.access_token.clear()
        self.refresh_token.clear()
        self.backend.logout()
        self.refresh_auth_status()
        self.account_log.append("Logged out.")

    def _revoke_session(self, access_token):
        worker = TaskWorker(self.backend.revoke_session, access_token)
        worker.signals.error.connect(self.account_log.append)
        self.start_worker(worker)

    def _worker_must_finish_on_close(self, worker):
        return getattr(worker, 'fn', None) in (self.backend.install_with_pip, self.backend.revoke_session)

    def closeEvent(self, event):
        if self._handover is not None:
            # The new version is opening; this window closes itself in a moment.
            event.ignore()
            return
        self._close_pending = True
        updating = any(getattr(worker, 'fn', None) == self.backend.install_with_pip for worker in self.active_workers)
        if updating:
            message = 'Closing after the update finishes. Please keep Tidekeeper open while installed files are replaced.'
        elif self.download_in_progress:
            message = 'Closing Tidekeeper — cancelling downloads. Waiting for active requests to finish; partial files are kept for retry.'
        else:
            message = 'Closing Tidekeeper — waiting for background requests to finish.'
        self.shutdown_notice.setText(message)
        self.shutdown_notice.show()
        self.setWindowTitle('Tidekeeper — closing…')
        self.body.setEnabled(False)
        for shortcut in self.findChildren(QShortcut):
            shortcut.setEnabled(False)
        if self.download_in_progress:
            self.cancel_downloads()
            event.ignore()
            return
        self.cancel_search()
        if self.login_polling or self._device_request_inflight:
            self._cancel_device_login()
        self._stop_device_login("")
        for worker in list(self.active_workers):
            # Updates and logout revocation must finish cleanly; other background
            # requests are cancellable so shutdown does not hang on network I/O.
            if not self._worker_must_finish_on_close(worker):
                worker.cancel()
        if self.active_workers:
            event.ignore()
            return
        if self._handed_over:
            # The new version owns the queue now. Closing a hidden window does not end the app.
            QTimer.singleShot(0, QApplication.quit)
        else:
            self._save_queue()
        event.accept()

    def login_with_token(self):
        if self._account_busy:
            return
        access_token = self.access_token.text().strip()
        if not access_token:
            self.account_log.append("Enter an access token first.")
            return
        self.token_login_button.setEnabled(False)
        self.account_log.append("Saving manual token…")
        worker = TaskWorker(self.backend.login_by_access_token, access_token, self.refresh_token.text())
        worker.signals.result.connect(self._manual_login_succeeded)
        worker.signals.error.connect(self.account_log.append)
        self._start_account_action(worker)

    def _manual_login_succeeded(self, status):
        self.access_token.clear()
        self.refresh_token.clear()
        self.on_auth_result(status)

    def run_doctor(self):
        # One check at a time: repeated clicks used to start parallel token checks.
        self.account_log.append("Checking your setup…")
        self.doctor_button.setEnabled(False)
        worker = TaskWorker(self.backend.run_doctor)
        worker.signals.result.connect(lambda output: self.account_log.append(output.strip()))
        worker.signals.error.connect(self.account_log.append)
        worker.signals.finished.connect(lambda: self.doctor_button.setEnabled(True))
        self.start_worker(worker)

    # ---------------------------------------------------------------- updates

    def show_updates(self):
        self.show_screen("account")
        self.account_scroll.ensureWidgetVisible(self.updates)

    def _open_activity(self):
        if self._activity_page == "account":
            self.show_updates()
        else:
            self.show_screen("downloads")

    def _update_changed(self):
        text = self.updates.sidebar_text
        self.update_toggle.setText(text)
        self.update_toggle.setVisible(bool(text))
        self._update_notice()
        self._update_queue_summary()

    def _dismiss_update_notice(self):
        self.updates.dismissed = True
        self._update_notice()

    def restart_for_update(self):
        """Open the updated app, and close this one once its window is up."""
        if self.updates.state != "ready" or self.download_in_progress or self._account_busy:
            return
        self._save_queue()
        self.updates.restarting()
        try:
            self._handover = self.backend.restart_into_update(self.updates.staged)
        except (UpdateError, OSError) as error:
            self.updates.restart_failed(f"The update could not be installed: {redact(error)}")
            return
        self.shutdown_notice.setText(f"Opening Tidekeeper {self.updates.release.version}…")
        self.shutdown_notice.show()
        self.body.setEnabled(False)
        self._handover_timer.start()

    def _watch_handover(self):
        state = self._handover.state()
        if state == "waiting":
            return
        self._handover_timer.stop()
        handover, self._handover = self._handover, None
        if state == "ready":
            self._handed_over = True
            self.hide()
            self.close()
            return
        message = "The new version did not open, so you are still using the previous one."
        try:
            handover.undo()
        except OSError as error:
            message = f"The previous version could not be put back ({redact(error)}). Download it from {RELEASES_URL}"
        self.shutdown_notice.hide()
        self.body.setEnabled(True)
        self.updates.restart_failed(message)

    # ------------------------------------------------------------------- demo

    def prepare_demo_state(self):
        self.search_text.setText("midnight")
        self.direct_text.setPlainText("https://tidal.com/browse/track/70973230")
        self.set_search_results(self.backend.search("midnight", Type.Track))
        if self.results:
            self.results_table.selectRow(0)
            self.queue = [queue_item(item) for item in self.results[:28]]
            for index, item in enumerate(self.queue):
                if index < 3:
                    item.status = "Done"
                    item.progress_percent = 100
                elif index == 3:
                    item.status = "Downloading"
                    item.progress_percent = 42
                    item.progress_label = "7/16 · 2.1 MB/s · 12s"
                elif index == 4:
                    item.status = "Failed"
                    item.status_detail = "The connection timed out. Retry this item when the connection is available."
            self.refresh_queue_table()
            self.queue_table.selectRow(0)
            self.download_log.setPlainText(
                "\n".join(f"Queued {item.title} - waiting for download slot" for item in self.queue) + "\n"
            )
        self.account_log.setPlainText(self.backend.run_doctor())


def configure_application_theme(app: QApplication):
    app.setStyle("Fusion")
    palette = QPalette()
    palette.setColor(QPalette.Window, QColor(TOKENS["bg"]))
    palette.setColor(QPalette.WindowText, QColor(TOKENS["text"]))
    palette.setColor(QPalette.Base, QColor(TOKENS["surface"]))
    palette.setColor(QPalette.AlternateBase, QColor(TOKENS["surface_alt"]))
    palette.setColor(QPalette.Text, QColor(TOKENS["text"]))
    palette.setColor(QPalette.Button, QColor(TOKENS["surface_alt"]))
    palette.setColor(QPalette.ButtonText, QColor(TOKENS["text"]))
    palette.setColor(QPalette.Light, QColor(TOKENS["surface_hover"]))
    palette.setColor(QPalette.Midlight, QColor(TOKENS["border_strong"]))
    palette.setColor(QPalette.Mid, QColor(TOKENS["border"]))
    palette.setColor(QPalette.Dark, QColor(TOKENS["bg"]))
    palette.setColor(QPalette.Shadow, QColor(TOKENS["bg"]))
    palette.setColor(QPalette.Highlight, QColor(TOKENS["accent"]))
    palette.setColor(QPalette.HighlightedText, QColor(TOKENS["on_accent"]))
    palette.setColor(QPalette.ToolTipBase, QColor(TOKENS["surface_hover"]))
    palette.setColor(QPalette.ToolTipText, QColor(TOKENS["text"]))
    palette.setColor(QPalette.PlaceholderText, QColor(TOKENS["muted"]))
    palette.setColor(QPalette.Link, QColor(TOKENS["accent"]))
    for role in (QPalette.Text, QPalette.ButtonText, QPalette.WindowText):
        palette.setColor(QPalette.Disabled, role, QColor(TOKENS["disabled"]))
    app.setPalette(palette)
    hints = app.styleHints()
    if hasattr(hints, "setColorScheme"):
        hints.setColorScheme(Qt.ColorScheme.Dark)


def build_window(backend: TidekeeperBackend) -> MainWindow:
    """Create the application and its window without showing it."""
    app = QApplication.instance() or QApplication([])
    app.setApplicationName("Tidekeeper")
    app.setApplicationDisplayName("Tidekeeper")
    app.setDesktopFileName("tidekeeper")
    # Prefer an installed theme icon; otherwise draw the brand mark so Windows
    # and macOS show a recognizable window and taskbar icon.
    icon = QIcon.fromTheme("tidekeeper")
    if icon.isNull():
        icon = brand_icon()
    app.setWindowIcon(icon)
    configure_application_theme(app)
    backend.initialize()
    window = MainWindow(backend)
    window.setWindowIcon(icon)
    return window


def run_app(backend: TidekeeperBackend):
    window = build_window(backend)
    window.show()
    # Once the window is really up, the version that opened it can close.
    QTimer.singleShot(0, signal_ready)
    QTimer.singleShot(10_000, clean_up)
    window.updates.start_automatic_checks()
    code = QApplication.instance().exec()
    window.updates.finish_on_exit(window._handed_over)
    return code
