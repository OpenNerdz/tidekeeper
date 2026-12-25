"""Use the desktop app the way a person does: real clicks on the real window.

Only TIDAL itself is replaced. Clicks go through Qt's event system, so a
control that is hidden, disabled, covered or off-screen fails the test, and
background work runs on the real worker threads. ``test_full_tour`` ends by
checking that it clicked every control in the window, so a new button that
nobody tests fails here.
"""

import copy
import os
import tempfile
import time
import unittest
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest import mock

from tidal_dl.enums import Type
from tidal_dl.runtime import DownloadCancelled, check_cancelled
from tidal_dl.settings import SETTINGS
from tidal_dl.updater import Release, UpdateError

try:
    from PySide6.QtCore import QMimeData, QPoint, QPointF, Qt, QUrl
    from PySide6.QtGui import QDragEnterEvent, QDropEvent
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QAbstractButton, QAbstractSpinBox, QApplication, QComboBox, QLabel
except ImportError:  # pragma: no cover - GUI extra not installed
    QApplication = None

SIZES = ((980, 640), (1180, 780), (1720, 1000))


def _backend():
    from tidal_dl.gui_app.backend import AuthChallenge, AuthStatus, DemoBackend, SearchItem

    class FakeTidal(DemoBackend):
        """In-memory TIDAL whose downloads wait until the test lets them go."""

        def __init__(self):
            super().__init__()
            self.signed_in = False
            self.calls = []
            self.saved_queue = []
            self.fail = {}
            self.warn = {}
            self.gate = Event()
            self.gate.set()
            self.update_gate = Event()
            self.update_gate.set()

        def auth_status(self):
            return AuthStatus("listener", "US", time.time() + 7200, True) if self.signed_in else \
                AuthStatus(None, None, 0, False)

        def start_device_login(self):
            self.calls.append("device login")
            return AuthChallenge("https://link.tidal.com/ABCDE", "ABCDE", 600, 1)

        def poll_device_login(self):
            self.signed_in = True
            status = self.auth_status()
            status.fresh_login = True
            return status

        def refresh_saved_login(self):
            self.calls.append("refresh login")
            return self.auth_status()

        def login_by_access_token(self, access_token, refresh_token=""):
            self.calls.append(("token", access_token, refresh_token))
            self.signed_in = True
            return self.auth_status()

        def logout(self):
            self.signed_in = False
            return self.auth_status()

        def search(self, text, kind):
            self.calls.append(("search", text, kind))
            if text == "nothing":
                return []
            if text == "offline":
                raise RuntimeError("TIDAL cannot be reached")
            kinds = [kind] if kind != Type.Null else [Type.Track, Type.Album, Type.Playlist, Type.Artist, Type.Video]
            return [SearchItem(item_kind, f"{item_kind.name} {number}", "" if item_kind == Type.Artist else "The Band",
                               "Max", f"{item_kind.value}{number}00", f"{number}:30", SimpleNamespace(id=number))
                    for item_kind in kinds for number in (1, 2, 3)]

        def artist_tracks(self, artist):
            return self.search(artist.title, Type.Track)

        def artist_videos(self, artist):
            return self.search(artist.title, Type.Video)

        def save_queue(self, items):
            self.saved_queue = [(item.title, item.status) for item in items]

        def download(self, item, log=None, progress=None):
            self.calls.append(("download", item.title, item.video_only))
            progress.begin_collection(2)
            progress.begin_entry(1, 2, item.title)
            progress.finish_entry(1, 2, True)
            log(f"Working on {item.title}\n")
            while not self.gate.wait(0.01):
                if progress.cancel_event.is_set():
                    raise DownloadCancelled()
            if item.title in self.fail:
                raise RuntimeError(self.fail.pop(item.title))
            if item.title in self.warn:
                progress.note_warning(self.warn.pop(item.title))
            progress.begin_entry(2, 2, item.title)
            progress.finish_entry(2, 2, True)

        def open_download_folder(self, path=""):
            self.calls.append(("open folder", path))
            return path

        def run_doctor(self):
            self.calls.append("doctor")
            return "[SUCCESS] Everything looks good."

        # Updates: the test decides what GitHub offers and how the restart goes.
        kind = "standalone"
        offered = None
        due = False
        update_error = ""
        handover_state = "failed"

        def update_kind(self):
            return self.kind

        def update_check_due(self):
            return self.due

        def check_for_update(self):
            self.calls.append("check")
            if self.update_error:
                raise UpdateError(self.update_error)
            return self.offered

        def prepare_update(self, release, progress):
            progress(3_000_000, 10_000_000)
            while not self.update_gate.wait(0.01):
                check_cancelled()
            if self.update_error:
                raise UpdateError(self.update_error)
            progress(10_000_000, 10_000_000)
            self.staged = mock.Mock()
            return self.staged

        def install_with_pip(self, release):
            self.update_gate.wait(10)
            if self.update_error:
                raise RuntimeError("Command: pip\nconflict\n" + self.update_error)
            return "pip finished"

        def restart_into_update(self, staged):
            if self.handover_state == "refused":
                raise UpdateError("The disk is full.")
            self.handover = mock.Mock()
            self.handover.state.side_effect = lambda: self.handover_state
            return self.handover

    return FakeTidal()


@unittest.skipIf(QApplication is None, "PySide6 is not installed")
class ClickThroughTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        from tidal_dl.gui_app import main_window

        self.saved_settings = copy.deepcopy(SETTINGS.__dict__)
        self.double_click = self.app.doubleClickInterval()
        self.backend = _backend()
        self.backend.initialize()
        browser = mock.patch.object(main_window.webbrowser, "open")
        self.browser = browser.start()
        self.addCleanup(browser.stop)
        self.dialogs = mock.patch.object(main_window, "QFileDialog").start()
        self.addCleanup(mock.patch.stopall)
        self.window = main_window.MainWindow(self.backend)
        self.window.show()
        self.window.activateWindow()
        QTest.qWaitForWindowActive(self.window, 2000)
        self.used = set()
        self.settle()

    def tearDown(self):
        self.backend.gate.set()
        self.backend.update_gate.set()
        self.window.close()
        self.wait_for(lambda: not self.window.active_workers, "background work did not stop")
        self.window.close()
        self.app.setDoubleClickInterval(self.double_click)
        SETTINGS.__dict__.clear()
        SETTINGS.__dict__.update(self.saved_settings)

    # ------------------------------------------------------------- driving

    def settle(self):
        for _ in range(3):
            self.app.processEvents()

    def wait_for(self, condition, message, timeout=10):
        deadline = time.monotonic() + timeout
        while not condition():
            if time.monotonic() > deadline:
                self.fail(message)
            QTest.qWait(5)
        self.settle()

    def idle(self):
        self.wait_for(lambda: not self.window.active_workers, "background work did not finish")

    def click(self, widget, position=None):
        name = widget.accessibleName() or getattr(widget, "text", lambda: "")() or widget.objectName()
        self.assertTrue(widget.isVisible(), f"{name!r} is not visible")
        self.assertTrue(widget.isEnabled(), f"{name!r} is disabled")
        position = position or widget.rect().center()
        spot = widget.mapTo(self.window, position)
        self.assertTrue(self.window.rect().contains(spot), f"{name!r} is outside the window")
        target = self.window.childAt(spot)
        self.assertTrue(target is widget or widget.isAncestorOf(target), f"{name!r} is covered by {target}")
        QTest.mouseClick(widget, Qt.LeftButton, Qt.NoModifier, position)
        self.used.add(widget)
        self.settle()

    def type_into(self, field, text):
        self.click(field if not hasattr(field, "viewport") else field.viewport())
        self.used.add(field)
        QTest.keyClick(field, Qt.Key_A, Qt.ControlModifier)
        for number, line in enumerate(text.split('\n')):
            if number:
                QTest.keyClick(field, Qt.Key_Return)
            QTest.keyClicks(field, line)
        self.settle()

    def choose(self, combo, text):
        # A combo box ignores clicks that follow its opening within the double-click time.
        self.app.setDoubleClickInterval(1)
        self.click(combo)
        QTest.qWait(10)
        view = combo.view()
        index = combo.model().index(combo.findText(text, Qt.MatchContains), 0)
        self.assertTrue(index.isValid(), f"{text!r} is not offered")
        view.scrollTo(index)
        QTest.mouseMove(view.viewport(), view.visualRect(index).center())
        QTest.mouseClick(view.viewport(), Qt.LeftButton, Qt.NoModifier, view.visualRect(index).center())
        self.app.setDoubleClickInterval(self.double_click)
        self.settle()
        self.assertIn(text, combo.currentText())

    def cell(self, table, row, column=1, *, double=False, keys=Qt.NoModifier):
        spot = table.visualRect(table.model().index(row, column)).center()
        self.assertTrue(table.isVisible() and table.viewport().rect().contains(spot), f"row {row} is not visible")
        QTest.mouseClick(table.viewport(), Qt.LeftButton, keys, spot)
        if double:
            QTest.mouseDClick(table.viewport(), Qt.LeftButton, keys, spot)
        self.settle()

    def rows(self, table, column=1):
        return [table.item(row, column).text() for row in range(table.rowCount()) if not table.isRowHidden(row)]

    def screen_is(self, name):
        self.assertEqual(self.window.screen, name)
        self.assertTrue(self.window.pages[name].isVisible())
        self.assertEqual([key for key, nav in self.window.nav.items() if nav.isChecked()], [name])

    def controls(self):
        """Every control a person can operate, by the name the window gives it."""
        window = self.window
        names = {id(value): name for name, value in vars(window).items()}
        found = {}
        for kind in (QAbstractButton, QComboBox, QAbstractSpinBox):
            for widget in window.findChildren(kind):
                # Skip parts that Qt builds inside its own widgets.
                if widget.metaObject().className() in ("QTableCornerButton", "QLineEditIconButton"):
                    continue
                found[widget] = names.get(id(widget)) or widget.accessibleName() or getattr(widget, "text", str)()
        return found

    def check_layout(self, state):
        """Nothing visible may be squashed, cut off or on top of its neighbour."""
        problems = []
        everything = [widget for widget in self.window.findChildren(QLabel) + list(self.controls())
                      if widget.isVisible() and widget.width()]
        for widget in everything:
            name = f"{state}: {type(widget).__name__} {getattr(widget, 'text', str)()[:40]!r}"
            hint = widget.minimumSizeHint() if isinstance(widget, (QComboBox, QAbstractSpinBox)) else widget.sizeHint()
            ignores_width = widget.sizePolicy().horizontalPolicy().name == "Ignored"
            if isinstance(widget, QLabel) and widget.wordWrap():
                if widget.height() < widget.heightForWidth(widget.width()):
                    problems.append(f"{name} wraps into too little height")
            elif not ignores_width and widget.width() < hint.width():
                problems.append(f"{name} is {widget.width()}px wide, needs {hint.width()}px")
            parent = widget.parentWidget()
            if not parent.rect().contains(widget.geometry()):
                problems.append(f"{name} sticks out of its container")
            for other in everything:
                if other is not widget and other.parentWidget() is parent and \
                        other.geometry().intersects(widget.geometry()):
                    problems.append(f"{name} overlaps {getattr(other, 'text', str)()!r}")
        self.assertEqual(problems, [])

    # --------------------------------------------------------------- tests

    def test_full_tour(self):
        # One long visit, in the order a new user would go.
        self.tour_sign_in()
        self.tour_search()
        self.tour_downloads()
        self.tour_links()
        self.tour_settings()
        self.tour_updates()
        self.tour_account()
        missed = sorted(name for widget, name in self.controls().items() if widget not in self.used)
        self.assertEqual(missed, [], "these controls were never clicked")

    def tour_sign_in(self):
        window = self.window
        self.screen_is("search")
        self.assertIn("Sign in to TIDAL", window.notice_text.text())
        self.assertEqual(window.session_toggle.text(), "Sign in")

        # The notice goes straight to a sign-in code.
        self.click(window.notice_button)
        self.wait_for(lambda: window.login_polling, "no sign-in code arrived")
        self.screen_is("account")
        self.assertEqual(window.login_code_label.text(), "ABCDE")
        self.click(window.open_login_button)
        self.browser.assert_called_with("https://link.tidal.com/ABCDE")

        # Cancel, start again and let TIDAL approve it.
        self.click(window.device_login_button)
        self.assertFalse(window.login_polling)
        self.assertFalse(window.login_code_label.isVisible())
        self.click(window.device_login_button)
        self.wait_for(lambda: window._signed_in, "sign-in did not complete")
        self.idle()
        self.assertEqual(window.auth_label.text(), "Signed in as listener")
        self.assertFalse(window.login_card.isVisible())
        self.assertFalse(window.notice.isVisible())
        self.assertEqual(window.session_toggle.text(), "Account")

    def tour_search(self):
        window, table = self.window, self.window.results_table
        self.click(window.search_toggle)
        self.screen_is("search")
        self.assertFalse(window.search_button.isEnabled())
        self.type_into(window.search_text, "the band")
        self.click(window.search_button)
        self.idle()
        self.assertEqual(table.rowCount(), 15)
        self.assertEqual(self.rows(table)[:4], ["Track 1", "Track 2", "Track 3", "Album 1"],
                         "results should keep TIDAL's order")

        # Every type filter searches again by itself.
        for segment, kind in zip(window.search_type.buttons[1:], ("Track", "Album", "Playlist", "Artist", "Video")):
            self.click(segment)
            self.idle()
            self.assertEqual(set(self.rows(table, 0)), {kind})
        self.click(window.search_type.buttons[0])
        self.idle()

        # Sorting, then a third click, returns to TIDAL's order.
        header = table.horizontalHeader()
        for expected in ("Album 1", "Video 3", "Track 1"):
            QTest.mouseClick(header.viewport(), Qt.LeftButton, Qt.NoModifier,
                             QPoint(header.sectionViewportPosition(1) + 20, header.height() // 2))
            self.settle()
            self.assertEqual(self.rows(table)[0], expected)

        # An artist opens their tracks or videos, and Back returns.
        self.click(window.search_type.buttons[4])
        self.idle()
        self.assertFalse(window.artist_tracks_button.isVisible())
        for control, kind in ((window.artist_tracks_button, "Track"), (window.artist_videos_button, "Video")):
            self.cell(table, 0)
            self.click(control)
            self.idle()
            self.assertEqual(set(self.rows(table, 0)), {kind})
            self.assertIn("by Artist 1", window.search_status.text())
            self.click(window.back_results_button)
            self.assertEqual(self.rows(table)[0], "Artist 1")
        self.cell(table, 1, double=True)
        self.idle()
        self.assertEqual(self.rows(table)[0], "Track 1")
        self.click(window.back_results_button)
        self.cell(table, 2, 6)
        self.idle()
        self.assertIn("by Artist 3", window.search_status.text())
        self.assertEqual(window.queue, [], "browsing must not queue anything")

        # Problems are explained in place.
        self.type_into(window.search_text, "nothing")
        QTest.keyClick(window.search_text, Qt.Key_Return)
        self.idle()
        self.assertTrue(window.results_empty._label.isVisible())
        self.assertIn("No results", window.results_empty._label.text())
        self.type_into(window.search_text, "offline")
        self.click(window.search_button)
        self.idle()
        self.assertEqual(window.search_status.text(), "TIDAL cannot be reached")

    def tour_downloads(self):
        window, results, queue = self.window, self.window.results_table, self.window.queue_table
        self.type_into(window.search_text, "the band")
        self.click(window.search_type.buttons[0])
        self.click(window.search_button)
        self.idle()
        # New results never inherit the old selection.
        self.cell(results, 0)
        self.click(window.search_button)
        self.idle()
        self.assertFalse(window.add_queue_button.isEnabled())
        self.assertFalse(window.download_now_button.isEnabled())

        # Line up two tracks with one selection, and an album by double-click.
        self.cell(results, 0)
        self.cell(results, 1, keys=Qt.ControlModifier)
        self.assertEqual(window.selection_label.text(), "2 selected")
        self.click(window.add_queue_button)
        self.cell(results, 3, double=True)
        self.assertEqual([item.title for item in window.queue], ["Track 1", "Track 2", "Album 1"])
        self.assertEqual(window.downloads_toggle.badge, "3")
        self.assertEqual(window.activity_title.text(), "3 items ready to download")

        # Start from the bar at the bottom, which reports progress on every page.
        self.backend.gate.clear()
        self.backend.fail["Track 2"] = "The connection timed out"
        self.backend.warn["Album 1"] = "Cover could not be saved"
        self.click(window.start_queue_button)
        self.wait_for(lambda: window.activity_title.text() == "Downloading Track 1", "download did not start")
        self.assertFalse(window.start_queue_button.isVisible())
        self.wait_for(lambda: window.activity_progress.percent > 0, "no overall progress")
        self.assertIn("0 of 3", window.activity_percent.text())
        self.check_layout("search while downloading")

        # Downloading something else joins the run instead of being refused.
        self.click(window.result_video_only)
        self.cell(results, 4)
        self.click(window.download_now_button)
        self.click(window.result_video_only)
        self.cell(results, 5, 6)
        self.assertEqual(len(window.queue), 5)
        self.assertIn("of 5", window.activity_percent.text())

        # Settings explain why they are locked.
        self.click(window.settings_toggle)
        self.assertIn("Locked while downloads", window.notice_text.text())
        self.assertFalse(window.pages["settings"].isEnabled())
        self.click(window.activity_bar, QPoint(200, 38))
        self.screen_is("downloads")
        self.click(window.search_toggle)
        self.click(window.downloads_toggle)
        self.screen_is("downloads")
        self.check_layout("downloads while downloading")

        self.backend.gate.set()
        self.idle()
        self.assertEqual([item.status for item in window.queue], ["Done", "Failed", "Partial", "Done", "Done"])
        self.assertIn(("download", "Album 2", True), self.backend.calls)
        self.assertIn(("download", "Album 3", False), self.backend.calls)
        self.assertEqual(window.activity_title.text(), "2 items did not finish")
        self.assertEqual(window.downloads_toggle.badge, "2")
        self.check_layout("downloads with problems")

        # Filters, and the reason for a failure in its own row.
        from tidal_dl.gui_app.widgets import SUBTEXT_ROLE

        every, todo, done, incomplete = window.queue_filter.buttons
        self.click(todo)
        self.assertEqual(self.rows(queue), [])
        self.assertTrue(window.queue_empty._label.isVisible())
        self.click(done)
        self.assertEqual(self.rows(queue), ["Track 1", "Album 2", "Album 3"])
        self.click(incomplete)
        self.assertEqual(self.rows(queue), ["Track 2", "Album 1"])
        self.assertEqual(queue.item(1, 1).data(SUBTEXT_ROLE), "The connection timed out")
        self.cell(queue, 1)
        self.assertEqual(window.queue_detail.text(), "The connection timed out")

        # Select-all under a filter must not touch rows the filter hides.
        QTest.keyClick(queue, Qt.Key_A, Qt.ControlModifier)
        self.click(window.remove_queue_button)
        self.assertEqual([item.title for item in window.queue], ["Track 1", "Album 2", "Album 3"])
        self.click(window.undo_queue_button)
        self.assertEqual(len(window.queue), 5)
        self.click(every)

        # Retry, then cancel, then resume.
        self.backend.gate.clear()
        self.click(window.retry_failed_button)
        self.wait_for(lambda: window.activity_title.text() == "Downloading Track 2", "retry did not start")
        self.click(window.cancel_queue_button)
        self.idle()
        self.assertEqual([item.status for item in window.queue], ["Done", "Cancelled", "Cancelled", "Done", "Done"])
        self.assertIn("cancelled", window.queue_status.text())
        self.backend.gate.set()
        self.assertEqual(window.start_queue_button.text(), "Resume")
        self.click(window.start_queue_button)
        self.idle()
        self.assertEqual({item.status for item in window.queue}, {"Done"})
        self.assertEqual(window.activity_title.text(), "All downloads finished")
        self.assertEqual(window.downloads_toggle.badge, "")
        self.assertEqual(self.backend.saved_queue[0], ("Track 1", "Done"))

        self.click(window.log_toggle)
        self.assertTrue(window.download_log.isVisible())
        self.assertIn("Working on Track 1", window.download_log.toPlainText())
        self.check_layout("downloads with the log open")
        self.click(window.log_toggle)
        self.assertFalse(window.download_log.isVisible())
        self.click(window.open_downloads_button)
        self.assertIn(("open folder", "/Music/Tidekeeper"), self.backend.calls)

        # Clear and undo, with the button and with the keyboard.
        self.cell(queue, 0)
        QTest.keyClick(queue, Qt.Key_Delete)
        self.assertEqual(len(window.queue), 4)
        QTest.keyClick(queue, Qt.Key_Z, Qt.ControlModifier)
        self.assertEqual(len(window.queue), 5)
        self.click(window.clear_done_button)
        self.assertEqual(window.queue, [])
        self.click(window.undo_queue_button)
        self.click(window.clear_queue_button)
        self.assertEqual(window.queue, [])
        self.assertEqual(window.activity_title.text(), "Nothing to download yet")

    def tour_links(self):
        window = self.window
        self.click(window.links_toggle)
        self.screen_is("links")
        self.assertFalse(window.direct_queue_button.isEnabled())
        self.type_into(window.direct_text, "https://tidal.com/album/1\n222")
        self.click(window.direct_queue_button)
        self.assertEqual([item.title for item in window.queue], ["https://tidal.com/album/1", "222"])
        self.assertEqual(window.direct_text.toPlainText(), "")
        self.assertIn("Added 2 items", window.links_status.text())

        with tempfile.TemporaryDirectory() as folder:
            links = Path(folder) / "links.txt"
            links.write_text("# favourites\nhttps://tidal.com/playlist/3\n", encoding="utf-8")
            self.dialogs.getOpenFileName.return_value = (str(links), "")
            self.click(window.direct_browse_button)
            self.assertEqual(window.direct_text.toPlainText(), str(links))
            self.click(window.direct_video_only)
            self.click(window.direct_download_button)
            self.idle()
        self.assertIn(("download", "https://tidal.com/playlist/3", True), self.backend.calls)
        self.assertEqual([item.status for item in window.queue], ["Queued", "Queued", "Done"])

        # Drop a link on another page: it lands in the box for review.
        self.click(window.search_toggle)
        mime = QMimeData()
        mime.setUrls([QUrl("https://tidal.com/track/9")])
        self.app.sendEvent(window, QDragEnterEvent(QPoint(400, 300), Qt.CopyAction, mime, Qt.LeftButton,
                                                   Qt.NoModifier))
        self.app.sendEvent(window, QDropEvent(QPointF(400, 300), Qt.CopyAction, mime, Qt.LeftButton, Qt.NoModifier))
        self.screen_is("links")
        self.assertEqual(window.direct_text.toPlainText(), "https://tidal.com/track/9")
        self.assertEqual(len(window.queue), 3)

    def tour_settings(self):
        window = self.window
        self.click(window.settings_toggle)
        self.screen_is("settings")
        self.assertFalse(window.save_settings_button.isEnabled())
        general, files, names, speed, advanced = window.settings_tabs.buttons

        self.dialogs.getExistingDirectory.return_value = "/Music/New"
        self.click(window.browse_path_button)
        self.assertEqual(window.download_path.text(), "/Music/New")
        self.choose(window.audio_quality, "HiFi")
        self.choose(window.priority_preset, "Selected quality, then lower")
        self.assertEqual(window.priority_preview.text(), "Tries HiFi, then High, then Normal.")
        self.choose(window.video_quality, "720p")
        self.assertEqual(window.settings_toggle.text(), "Settings •")

        # Discard puts everything back.
        self.click(window.reload_settings_button)
        self.assertEqual(window.download_path.text(), "/Music/Tidekeeper")
        self.assertEqual(window.settings_toggle.text(), "Settings")
        self.choose(window.audio_quality, "HiFi")

        pages = {general: ("checkExist", "checkForUpdates"),
                 files: ("saveCovers", "lyricFile", "saveAlbumInfo", "saveAsFlac", "usePlaylistFolder",
                         "includeEP", "downloadVideos", "saveReceipts"),
                 speed: ("multiThread", "downloadDelay", "adaptiveRateLimit"),
                 advanced: ("showProgress", "showTrackInfo")}
        self.assertEqual(sorted(key for keys in pages.values() for key in keys), sorted(window.checks))
        expected = {}
        for tab, keys in pages.items():
            self.click(tab)
            for key in keys:
                switch = window.checks[key]
                before = switch.isChecked()
                window.settings_stack.currentWidget().ensureWidgetVisible(switch)
                self.settle()
                self.click(switch)
                self.assertEqual(switch.isChecked(), not before, key)
                expected[key] = not before

        # Clicking the words works as well as clicking the switch.
        self.click(files)
        line = window.checks["saveCovers"].parentWidget()
        self.click(line, QPoint(40, 15))
        self.assertEqual(window.checks["saveCovers"].isChecked(), not expected["saveCovers"])
        expected["saveCovers"] = not expected["saveCovers"]

        self.click(names)
        for field, text in ((window.album_format, "{ArtistName}/{AlbumTitle}"), (window.playlist_format, "{PlaylistName}"),
                            (window.track_format, "{TrackTitle}"), (window.video_format, "{VideoTitle}")):
            self.type_into(field, text)

        self.click(speed)
        self.assertTrue(window.concurrent_tracks.isEnabled())
        self.assertFalse(window.request_interval.isEnabled())
        self.click(window.checks["downloadDelay"])
        expected["downloadDelay"] = True
        for spin in (window.concurrent_tracks, window.segment_workers, window.request_interval):
            before = spin.value()
            self.click(spin, QPoint(spin.width() - 12, 8))
            self.assertGreater(spin.value(), before, "the up arrow does nothing")

        self.click(advanced)
        self.choose(window.language, window.language.itemText(1))
        self.choose(window.api_client, window.api_client.itemText(window.api_client.count() - 1))

        wanted = window.collect_settings_values()
        self.click(window.save_settings_button)
        self.assertEqual(window.settings_status.text(), "Saved")
        self.assertEqual(window.settings_toggle.text(), "Settings")
        self.assertEqual({key: getattr(SETTINGS, key) for key in expected}, expected)
        self.assertEqual((SETTINGS.audioQuality.name, SETTINGS.trackFileFormat, SETTINGS.concurrentTracks),
                         ("HiFi", "{TrackTitle}", wanted["concurrentTracks"]))

        QTest.keyClick(window, Qt.Key_Escape)
        self.settle()
        self.screen_is("links")

    def update_to(self, state):
        updates = self.window.updates
        self.wait_for(lambda: updates.state == state, f"the update did not become {state}: {updates.detail.text()}")
        self.settle()

    def tour_updates(self):
        window, updates, backend = self.window, self.window.updates, self.backend
        self.click(window.session_toggle)
        self.assertFalse(window.update_toggle.isVisible())
        self.scroll_to(updates.check_button)
        self.click(updates.check_button)
        self.idle()
        self.assertEqual(updates.detail.text(), "You have the latest version.")
        backend.update_error = "Could not reach GitHub."
        self.click(updates.check_button)
        self.idle()
        self.assertEqual(updates.detail.text(), "Could not reach GitHub.")
        backend.update_error = ""

        # A new version shows in the sidebar of every page and leads to what is new.
        backend.offered = Release("2099.1.1.0", "• Faster downloads")
        self.click(updates.check_button)
        self.idle()
        self.click(window.search_toggle)
        self.assertEqual(window.update_toggle.text(), "Update available")
        self.click(window.update_toggle)
        self.screen_is("account")
        self.assertIn("2099.1.1.0 is available", updates.title.text())
        self.assertIn("Faster downloads", updates.notes.toPlainText())

        # Progress shows on every page, and cancelling keeps this version.
        backend.update_gate.clear()
        self.click(updates.update_button)
        self.wait_for(lambda: updates.percent == 30, "no progress arrived")
        self.assertIn("3 of 10 MB", updates.detail.text())
        self.click(window.search_toggle)
        self.assertEqual(window.update_toggle.text(), "Updating · 30%")
        self.assertEqual(window.activity_title.text(), "Downloading Tidekeeper 2099.1.1.0")
        self.assertEqual(window.activity_percent.text(), "30%")
        self.click(window.activity_bar)
        self.screen_is("account")
        self.click(updates.cancel_button)
        self.idle()
        self.assertEqual(updates.state, "available")

        # Ready: "Later" puts the reminder away but keeps the update.
        backend.update_gate.set()
        self.click(updates.update_button)
        self.update_to("ready")
        self.assertIn("2099.1.1.0 is ready", window.notice_text.text())
        self.click(window.notice_later_button)
        self.assertFalse(window.notice.isVisible())
        self.assertEqual(window.update_toggle.text(), "Restart to update")

        # A new version whose window never opens is undone, and everything still works.
        self.click(updates.restart_button)
        self.update_to("available")
        backend.handover.undo.assert_called_once()
        backend.staged.release.assert_called_once()
        self.assertIn("did not open", updates.detail.text())
        self.assertTrue(window.body.isEnabled())
        self.assertFalse(window.shutdown_notice.isVisible())
        backend.handover_state = "refused"
        self.scroll_to(updates.update_button)
        self.click(updates.update_button)
        self.update_to("ready")
        self.click(window.search_toggle)
        self.click(window.notice_restart_button)
        self.update_to("available")
        self.assertIn("The disk is full.", updates.detail.text())

    def tour_account(self):
        window = self.window
        self.click(window.session_toggle)
        self.idle()
        self.assertGreater(window.supporters_list.count(), 0)
        self.click(window.refresh_supporters_button)
        self.idle()
        first = window.supporters_list.item(0)
        window.supporters_list.itemActivated.emit(first)
        self.browser.assert_called_with(f"https://github.com/{first.data(Qt.UserRole)}")

        for control, call, message in ((window.doctor_button, "doctor", "Everything looks good"),
                                       (window.refresh_login_button, "refresh login", "Signed in as listener")):
            self.scroll_to(control)
            self.click(control)
            self.idle()
            self.assertIn(call, self.backend.calls)
            self.assertIn(message, window.account_log.toPlainText())
            self.assertTrue(control.isEnabled())

        self.click(window.logout_button)
        self.assertEqual(window.auth_label.text(), "Signed out")
        self.assertFalse(window.logout_button.isEnabled())
        self.assertTrue(window.login_card.isVisible())
        self.assertFalse(window.access_token.isVisible())
        self.click(window.token_toggle)
        for field, text in ((window.access_token, "sample-access"), (window.refresh_token, "sample-refresh")):
            self.scroll_to(field)
            self.type_into(field, text)
        self.scroll_to(window.token_login_button)
        self.click(window.token_login_button)
        self.idle()
        self.assertIn(("token", "sample-access", "sample-refresh"), self.backend.calls)
        self.assertEqual(window.access_token.text(), "")
        self.assertNotIn("sample-access", window.account_log.toPlainText())
        self.assertTrue(window._signed_in)

    def scroll_to(self, widget):
        from PySide6.QtWidgets import QScrollArea

        area = widget.parentWidget()
        while not isinstance(area, QScrollArea):
            area = area.parentWidget()
        self.settle()
        area.ensureWidgetVisible(widget)
        self.settle()

    # ------------------------------------------------------------- updates

    def offer_update(self, kind="standalone"):
        self.backend.signed_in = True
        self.window.refresh_auth_status()
        self.backend.offered = Release("2099.1.1.0", "• Faster downloads\n" * 12)
        self.window.updates.kind = kind
        self.click(self.window.session_toggle)
        self.window.updates.check()
        self.idle()

    def start_music(self):
        self.backend.gate.clear()
        self.window._download_items(self.backend.search("song", Type.Track)[:1])
        self.settle()
        self.assertTrue(self.window.download_in_progress)

    def test_update_states_fit_at_every_size(self):
        window, updates = self.window, self.window.updates
        self.offer_update()
        for state in ("idle", "checking", "available", "downloading", "installing", "ready", "restarting"):
            updates._set_state(state)
            for size in SIZES:
                window.resize(*size)
                self.settle()
                self.click(window.search_toggle)
                self.check_layout(f"search, update {state} at {size}")
                self.click(window.session_toggle)
                self.check_layout(f"account, update {state} at {size}")
                shown = [control for control in (updates.update_button, updates.restart_button, updates.cancel_button)
                         if control.isVisible()]
                if shown and window.update_toggle.isVisible():
                    self.click(window.update_toggle)
                    # The button that matters is on screen without scrolling.
                    spot = shown[0].mapTo(window.account_scroll.viewport(), shown[0].rect().bottomRight())
                    self.assertTrue(window.account_scroll.viewport().rect().contains(spot), f"{state} at {size}")
        updates._set_state("idle")

    def test_restart_hands_over_to_the_new_version(self):
        self.offer_update()
        self.click(self.window.updates.update_button)
        self.update_to("ready")
        self.backend.handover_state = "waiting"
        self.click(self.window.notice_restart_button)
        self.assertFalse(self.window.body.isEnabled())
        self.assertFalse(self.window.close(), "must wait for the new window")
        with mock.patch.object(self.backend, "save_queue") as save, \
                mock.patch.object(QApplication, "quit") as leave:
            self.backend.handover_state = "ready"
            self.wait_for(lambda: leave.called, "the old window did not close")
            save.assert_not_called()  # the queue belongs to the new version now
        self.window.updates.finish_on_exit(True)
        self.backend.staged.install.assert_not_called()
        self.backend.staged.release.assert_called_once()

    def test_waiting_update_is_installed_when_the_app_closes(self):
        self.offer_update()
        self.click(self.window.updates.update_button)
        self.update_to("ready")
        self.assertTrue(self.window.close())
        self.window.updates.finish_on_exit(False)
        self.backend.staged.install.assert_called_once()
        self.backend.staged.release.assert_called_once()

    def test_update_never_interrupts_music_downloads(self):
        window, updates = self.window, self.window.updates
        self.offer_update()
        self.start_music()
        self.click(window.session_toggle)
        self.click(updates.update_button)
        self.assertIn("Track 1", window.activity_title.text())
        self.update_to("ready")
        self.assertFalse(updates.restart_button.isEnabled())
        self.assertFalse(window.notice_restart_button.isVisible())
        window.restart_for_update()
        self.assertEqual(updates.state, "ready")
        self.assertTrue(window.download_in_progress)
        self.backend.gate.set()
        self.idle()
        self.assertEqual([item.status for item in window.queue], ["Done"])
        self.assertTrue(updates.restart_button.isEnabled())
        self.assertTrue(window.notice_restart_button.isVisible())

    def test_pip_update_and_downloads_take_turns(self):
        window, updates = self.window, self.window.updates
        self.offer_update("pip")
        self.start_music()
        self.assertFalse(updates.update_button.isEnabled())
        self.assertIn("when your downloads finish", updates.detail.text())
        self.backend.gate.set()
        self.idle()
        self.backend.update_gate.clear()
        self.click(window.session_toggle)
        self.click(updates.update_button)
        self.assertEqual(updates.state, "installing")
        window._download_items(self.backend.search("other", Type.Track)[1:2])
        self.assertFalse(window.download_in_progress)
        self.assertIn("Wait for", window.queue_status.text())
        self.assertFalse(window.close(), "pip must not be stopped half way")
        window._close_pending = False
        window.body.setEnabled(True)
        self.backend.update_gate.set()
        self.update_to("ready")
        self.assertIn("pip finished", window.account_log.toPlainText())

    def test_failed_update_says_why_and_can_be_tried_again(self):
        for kind in ("standalone", "pip"):
            self.offer_update(kind)
            self.backend.update_error = "The new version did not start."
            self.click(self.window.updates.update_button)
            self.idle()
            self.assertEqual(self.window.updates.detail.text(), "The new version did not start.")
            self.assertTrue(self.window.updates.update_button.isEnabled())
            self.backend.update_error = ""

    def test_closing_while_an_update_downloads_discards_it(self):
        self.offer_update()
        self.backend.update_gate.clear()
        self.click(self.window.updates.update_button)
        self.window.close()
        self.idle()
        self.assertIsNone(self.window.updates.staged)

    def test_automatic_checks_are_quiet_and_optional(self):
        updates = self.window.updates
        self.backend.offered = Release("2099.1.1.0")
        for reason, due, wanted, kind in (("not due", False, True, "standalone"), ("turned off", True, False, "standalone"),
                                          ("nothing it could install", True, True, "source")):
            self.backend.due, SETTINGS.checkForUpdates, updates.kind = due, wanted, kind
            updates.check_quietly()
            self.idle()
            self.assertNotIn("check", self.backend.calls, reason)
        updates.kind = "standalone"
        self.backend.update_error = "offline"
        updates.check_quietly()
        self.idle()
        self.assertEqual((updates.state, updates._problem), ("idle", ""))
        self.backend.update_error = ""
        updates.check_quietly()
        self.assertEqual(updates.state, "idle")
        self.idle()
        self.assertTrue(self.window.update_toggle.isVisible())

    def test_clicking_during_a_quiet_check_is_not_ignored(self):
        updates = self.window.updates
        self.offer_update()
        self.backend.due = True
        updates.check_quietly()
        self.click(updates.update_button)  # the check's answer must not undo this
        self.update_to("ready")
        self.idle()
        self.assertEqual(updates.state, "ready")

    def test_source_copy_offers_no_install(self):
        self.offer_update("source")
        self.assertFalse(self.window.updates.update_button.isVisible())
        self.assertFalse(self.window.update_toggle.isVisible())
        self.assertIn("git pull", self.window.updates.detail.text())

    def test_every_page_fits_at_every_size(self):
        window = self.window
        for signed_in in (False, True):
            self.backend.signed_in = signed_in
            window.refresh_auth_status()
            for size in SIZES:
                window.resize(*size)
                self.settle()
                for name, nav in window.nav.items():
                    self.click(nav)
                    self.screen_is(name)
                    if name != "settings":
                        self.check_layout(f"{name} at {size}, signed in: {signed_in}")
                        continue
                    for tab in window.settings_tabs.buttons:
                        self.click(tab)
                        self.check_layout(f"settings / {tab.text()} at {size}")

    def test_keyboard_reaches_every_page(self):
        for key, name in ((Qt.Key_L, "links"), (Qt.Key_D, "downloads"), (Qt.Key_Comma, "settings"),
                          (Qt.Key_F, "search")):
            QTest.keyClick(self.window, key, Qt.ControlModifier)
            self.settle()
            self.screen_is(name)
        self.assertTrue(self.window.search_text.hasFocus())

    def test_closing_during_a_download_cancels_it_first(self):
        window = self.window
        self.backend.signed_in = True
        self.backend.gate.clear()
        self.click(window.links_toggle)
        self.type_into(window.direct_text, "123")
        self.click(window.direct_download_button)
        self.wait_for(lambda: window.queue[0].status == "Downloading", "download did not start")
        window.close()
        self.wait_for(lambda: not window.isVisible(), "the window did not close")
        self.assertEqual(self.backend.saved_queue, [("123", "Cancelled")])


if __name__ == "__main__":
    unittest.main()
