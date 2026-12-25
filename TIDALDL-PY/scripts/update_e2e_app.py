"""An old Tidekeeper for the packaged update test. Never released.

PyInstaller packages this file, and scripts/update_e2e.py runs the result. It is
the real desktop app, except that it claims to be an old version, reads "GitHub"
from a local folder, and presses its own buttons.
"""
import os
import sys
from pathlib import Path
from urllib.parse import urlsplit

import tidal_dl.printf

tidal_dl.printf.VERSION = "2020.1.1.0"

import requests  # noqa: E402
from PySide6.QtCore import QTimer  # noqa: E402

from tidal_dl import updater  # noqa: E402
from tidal_dl.gui_app import main_window  # noqa: E402
from tidal_dl.gui_app.backend import TidekeeperBackend  # noqa: E402

FOLDER = Path(os.environ["TIDEKEEPER_E2E_FOLDER"])
MODE = os.environ["TIDEKEEPER_E2E_MODE"]


class LocalGitHub(requests.adapters.BaseAdapter):
    def send(self, request, **_options):
        response = requests.Response()
        response.request, response.url = request, request.url
        path = FOLDER / Path(urlsplit(request.url).path).name
        response.status_code = 200 if path.is_file() else 404
        if path.is_file():
            response.raw = path.open("rb")
            response.headers["Content-Length"] = str(path.stat().st_size)
        return response

    def close(self):
        pass


def session():
    result = requests.Session.__new__(requests.Session)
    result.__init__()
    result.mount("https://", LocalGitHub())
    return result


def finish(message, code):
    (FOLDER / "result").write_text(message, encoding="utf-8")
    os._exit(code)


def drive(window):
    """Act on whatever the update card shows."""
    updates = window.updates
    restarted = False

    def step():
        nonlocal restarted
        if restarted and updates.state == "available":
            finish(updates.detail.text(), 0 if MODE == "broken" else 1)
        elif updates._problem:
            finish(updates._problem, 1)
        elif updates.state == "idle":
            updates.check_button.click()
        elif updates.state == "available":
            updates.update_button.click()
        elif updates.state == "ready":
            (FOLDER / "result").write_text("ready", encoding="utf-8")
            if MODE == "close":
                window.close()
            else:
                restarted = True
                window.restart_for_update()

    window.e2e_timer = QTimer(window)
    window.e2e_timer.timeout.connect(step)
    window.e2e_timer.start(100)


def main():
    if MODE == "broken" and len(sys.argv) > 1:
        # Playing the bad new version: it passes the start-up test...
        tidal_dl.printf.VERSION = (FOLDER / "version").read_text(encoding="utf-8")
        return updater.run_self_test(sys.argv[1:])
    if updater.READY_VARIABLE in os.environ:
        return 1  # ...but its window never opens.
    updater.APP = "tidekeeper-gui"
    updater.requests = type("LocalRequests", (), {
        "Session": staticmethod(session), "RequestException": requests.RequestException,
        "ConnectionError": requests.ConnectionError})
    build = main_window.build_window

    def build_and_drive(backend):
        window = build(backend)
        drive(window)
        return window

    main_window.build_window = build_and_drive
    return main_window.run_app(TidekeeperBackend())


if __name__ == "__main__":
    raise SystemExit(main())
