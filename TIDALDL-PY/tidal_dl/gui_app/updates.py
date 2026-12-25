"""The Updates card: what version is installed, what is new, and one button to act.

The card owns the update from check to "ready to restart". The main window
decides when a restart is allowed and hands over to the new version.
"""

from __future__ import annotations

import logging
import time

from PySide6.QtCore import QTimer, Signal
from PySide6.QtWidgets import QPlainTextEdit

from ..runtime import redact
from ..settings import SETTINGS
from ..updater import UpdateError
from .widgets import Card, ProgressBar, button, hint, label, log_view, row
from .workers import TaskWorker

FIRST_CHECK_MS = 3_000
CHECK_AGAIN_MS = 60 * 60 * 1000


def _when(timestamp: float) -> str:
    moment, now = time.localtime(timestamp), time.localtime()
    day = "today" if moment[:3] == now[:3] else time.strftime("%d %B", moment).lstrip("0")
    return f"{day} at {time.strftime('%H:%M', moment)}"


class UpdateCard(Card):
    """``state`` is idle, checking, available, downloading, installing, ready or restarting."""

    changed = Signal()
    restart_requested = Signal()
    _progressed = Signal(object, object)

    def __init__(self, backend, start_worker, start_exclusive, log):
        super().__init__("Updates", padded=True)
        self.backend = backend
        self._start_worker = start_worker
        # pip replaces files this process uses, so nothing else may run meanwhile.
        self._start_exclusive = start_exclusive
        self._log = log
        self.kind = backend.update_kind()
        self.state = "idle"
        self.release = None
        self.staged = None
        self.percent = 0
        self.dismissed = False
        self._bytes = (0, 0)
        self._prepared = None
        self._worker = None
        self._problem = ""
        self._checked_now = False
        self._downloads_running = False

        self.title = label("", "Headline", wrap=True)
        self.detail = hint("")
        self.notes = log_view("")
        self.notes.setObjectName("Notes")
        self.notes.setLineWrapMode(QPlainTextEdit.WidgetWidth)
        self.notes.setAccessibleName("What's new")
        self.notes.setFixedHeight(112)
        self.progress = ProgressBar()
        self.check_button = button("Check for updates", tooltip="Ask GitHub for the latest version.")
        self.update_button = button("Update now", "primary", glyph="download",
                                    tooltip="Download, check and test the new version.")
        self.restart_button = button("Restart now", "primary", tooltip="Reopen Tidekeeper in the new version.")
        self.cancel_button = button("Cancel", "ghost", tooltip="Stop and keep the version you have.")
        for widget in (self.title, self.detail, self.progress):
            self.body.addWidget(widget)
        self.body.addLayout(row(self.check_button, self.update_button, self.restart_button, self.cancel_button, None))
        self.body.addWidget(self.notes)

        self.check_button.clicked.connect(self.check)
        self.update_button.clicked.connect(self.install)
        self.restart_button.clicked.connect(self.restart_requested)
        self.cancel_button.clicked.connect(self.cancel)
        self._progressed.connect(self._show_progress)
        self._timer = QTimer(self)
        self._timer.timeout.connect(self.check_quietly)
        self._refresh()

    # ------------------------------------------------------------- checking

    def start_automatic_checks(self):
        release = self.backend.known_update()
        if release is not None and SETTINGS.checkForUpdates and self.kind != "source":
            self.release = release
            self._set_state("available")
        QTimer.singleShot(FIRST_CHECK_MS, self.check_quietly)
        self._timer.start(CHECK_AGAIN_MS)

    def check_quietly(self):
        if (SETTINGS.checkForUpdates and self.kind != "source" and self.state in ("idle", "available")
                and self._worker is None and self.backend.update_check_due()):
            self._check(quiet=True)

    def check(self):
        if self.state not in ("idle", "available"):
            return
        running = self._worker is not None
        self._set_state("checking")
        # A quiet check that is already under way becomes this one.
        if not running:
            self._check(quiet=False)

    def _check(self, quiet: bool):
        if not quiet:
            self._set_state("checking")
        worker = self._worker = TaskWorker(self.backend.check_for_update)

        # An update started meanwhile takes over, and this answer no longer matters.
        def checked(release):
            if self._worker is worker:
                self._worker = None  # answered, so another check can start
                self._checked_now = True
                self.release = release
                self._set_state("available" if release is not None else "idle")

        def failed(message):
            if self._worker is worker and self.state == "checking":
                self._worker = None
                self._set_state("available" if self.release is not None else "idle", message)
            else:
                logging.debug("Update check failed: %s", message)

        def finished():
            if self._worker is worker:
                self._worker = None
                if self.state == "checking":  # cancelled while closing
                    self._set_state("idle")

        worker.signals.result.connect(checked)
        worker.signals.error.connect(failed)
        worker.signals.finished.connect(finished)
        self._start_worker(worker)

    # ----------------------------------------------------------- installing

    def install(self):
        # A quiet check may be under way; it only looks, so it does not block this.
        if self.state != "available" or self.release is None or self.kind == "source":
            return
        if self.kind == "pip":
            if self._downloads_running:
                return
            self._set_state("installing")
            worker = self._worker = TaskWorker(self.backend.install_with_pip, self.release)
            worker.signals.result.connect(self._pip_finished)
            worker.signals.error.connect(self._install_failed)
            worker.signals.finished.connect(self._clear_worker)
            self._start_exclusive(worker)
            return
        self.percent, self._bytes, self._prepared = 0, (0, 0), None
        self._set_state("downloading")
        worker = self._worker = TaskWorker(self._prepare, self.release)
        worker.signals.error.connect(self._install_failed)
        worker.signals.finished.connect(lambda: self._prepare_finished(worker))
        self._start_worker(worker)

    def _prepare(self, release):
        """Runs on a worker thread."""
        shown = -1

        def progress(done, total):
            nonlocal shown
            percent = done * 100 // total
            if percent != shown:
                shown = percent
                self._progressed.emit(done, total)

        # Kept here rather than returned: a cancelled worker drops its result,
        # and the downloaded file still has to be removed.
        self._prepared = (self.backend.prepare_update(release, progress),)

    def _show_progress(self, done, total):
        if self.state == "downloading":
            self._bytes, self.percent = (done, total), done * 100 // total
            self._refresh()

    def _prepare_finished(self, worker):
        self._worker = None
        prepared, self._prepared = self._prepared, None
        if prepared and not worker.cancelled:
            self.staged = prepared[0]
            self._ready()
        else:
            if prepared and prepared[0] is not None:
                prepared[0].release()
            if self.state == "downloading":
                self._set_state("available")

    def _pip_finished(self, output):
        self._log(output)
        self._ready()

    def _ready(self):
        self.dismissed = False
        self._set_state("ready")

    def _install_failed(self, message):
        self._log(message)
        self._set_state("available", message.strip().splitlines()[-1] if message.strip() else "The update failed.")

    def _clear_worker(self):
        self._worker = None

    def cancel(self):
        if self.state == "downloading" and self._worker is not None:
            self._worker.cancel()
            self.cancel_button.setEnabled(False)

    # ----------------------------------------------------------- restarting

    def restarting(self):
        self._set_state("restarting")

    def restart_failed(self, message: str):
        if self.staged is not None:
            self.staged.release()
            self.staged = None
        self._install_failed(message)

    def finish_on_exit(self, handed_over: bool):
        """Put a waiting update in place as the app closes."""
        staged, self.staged = self.staged, None
        if staged is None:
            return
        try:
            if not handed_over:
                staged.install()
        except (UpdateError, OSError) as error:
            logging.warning("The update was not installed on exit: %s", redact(error))
        finally:
            staged.release()

    # -------------------------------------------------------------- showing

    def set_downloads_running(self, running: bool):
        if running != self._downloads_running:
            self._downloads_running = running
            self._refresh()

    @property
    def sidebar_text(self) -> str:
        return {"available": "Update available" if self.kind != "source" else "",
                "downloading": f"Updating · {self.percent}%", "installing": "Updating…",
                "ready": "Restart to update"}.get(self.state, "")

    def _set_state(self, state: str, problem: str = ""):
        self.state, self._problem = state, problem
        self._refresh()

    def _refresh(self):
        state, version = self.state, self.release.version if self.release else ""
        title, detail = f"Tidekeeper {self.backend.version()}", ""
        if state == "checking":
            detail = "Checking for updates…"
        elif state == "available":
            title = f"Version {version} is available"
            detail = f"You have {self.backend.version()}."
            if self.kind == "source":
                detail += " This copy runs from its source folder, so update it with git pull."
            elif self.kind == "pip" and self._downloads_running:
                detail += " You can update when your downloads finish."
        elif state == "downloading":
            title = f"Downloading version {version}"
            done, total = (size / 1_000_000 for size in self._bytes)
            detail = ("Checking and testing the new version…" if self._bytes[1] and self._bytes[0] == self._bytes[1]
                      else f"{done:.0f} of {total:.0f} MB. You can keep using Tidekeeper." if total else "Starting…")
        elif state == "installing":
            title = f"Installing version {version}"
            detail = "This can take a minute. Please keep Tidekeeper open."
        elif state == "ready":
            title = f"Version {version} is ready"
            detail = ("Restart when your downloads finish." if self._downloads_running else
                      "Restart now, or carry on: it will be used the next time you open Tidekeeper.")
        elif state == "restarting":
            title, detail = f"Opening version {version}…", ""
        elif self._checked_now:
            detail = "You have the latest version."
        else:
            checked = self.backend.last_update_check()
            detail = f"Last checked {_when(checked)}." if checked else ""
        self.title.setText(title)
        self.detail.setText(self._problem or detail)
        self.detail.setVisible(bool(self._problem or detail))
        notes = self.release.notes if self.release and state == "available" else ""
        if notes != self.notes.toPlainText():
            self.notes.setPlainText(notes)
        self.notes.setVisible(bool(notes))
        self.progress.setVisible(state == "downloading")
        self.progress.set_progress(self.percent)
        self.check_button.setVisible(state in ("idle", "checking"))
        self.check_button.setEnabled(state == "idle")
        self.update_button.setVisible(state == "available" and self.kind != "source")
        self.update_button.setEnabled(not (self.kind == "pip" and self._downloads_running))
        self.restart_button.setVisible(state == "ready")
        self.restart_button.setEnabled(not self._downloads_running)
        self.cancel_button.setVisible(state == "downloading")
        self.cancel_button.setEnabled(not (self._worker is not None and self._worker.cancelled))
        self.changed.emit()
