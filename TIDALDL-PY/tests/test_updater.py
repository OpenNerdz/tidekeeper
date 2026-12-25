"""The updater against a pretend GitHub, with real files and real processes."""
import hashlib
import io
import json
import logging
import os
import stat
import sys
import tarfile
import tempfile
import time
import unittest
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest import mock

import requests

import tidal_dl
from tidal_dl import updater
from tidal_dl.paths import PATHS
from tidal_dl.runtime import DownloadCancelled, job_context

NEW = "2099.1.1.0"
ASSET = "tidekeeper-Linux-x86_64.tar.gz"
DOWNLOADS = f"{updater.PROJECT_URL}/releases/download/v{NEW}/"
# A stand-in for the packaged app: it answers the start-up test, reports that its
# window opened, and then keeps running.
APP_SCRIPT = """#!/bin/sh
if [ "$1" = --self-test ]; then %(test)s; exit 0; fi
if [ -n "$TIDEKEEPER_READY_FILE" ]; then %(ready)s; fi
exec sleep 30
"""


def app_script(version=NEW, test=None, ready=None):
    return (APP_SCRIPT % {
        "test": test or f'printf {version} > "$2"',
        "ready": ready or f'printf {version} > "$TIDEKEEPER_READY_FILE"',
    }).encode()


def archive(content, name="tidekeeper", **attributes):
    output = io.BytesIO()
    with tarfile.open(fileobj=output, mode="w:gz") as bundle:
        member = tarfile.TarInfo(name)
        member.size, member.mode = len(content), 0o755
        for key, value in attributes.items():
            setattr(member, key, value)
        bundle.addfile(member, io.BytesIO(content))
    return output.getvalue()


class Response:
    def __init__(self, status=200, body=b"", headers=None, break_after=None):
        self.status_code, self.body, self.break_after = status, body, break_after
        self.headers = {"Content-Length": str(len(body)), **(headers or {})}

    is_redirect = property(lambda self: "Location" in self.headers)

    def iter_content(self, chunk_size):
        size = min(chunk_size, 64)
        for start in range(0, len(self.body), size):
            if self.break_after is not None and start >= self.break_after:
                raise requests.ConnectionError("connection dropped")
            yield self.body[start:start + size]

    def close(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *_):
        pass


class GitHub:
    """Serves pages by URL. ``breaks`` drops that many downloads part way."""

    def __init__(self, pages=None, breaks=0, resumes=True):
        self.pages, self.breaks, self.resumes = pages or {}, breaks, resumes
        self.requests = []

    def get(self, url, headers, **options):
        self.requests.append(SimpleNamespace(url=url, headers=headers, options=options))
        page = self.pages.get(url, Response(404))
        if isinstance(page, Exception):
            raise page
        if isinstance(page, Response):
            return page
        dropped = None
        if self.breaks and len(page) > 200:
            self.breaks -= 1
            dropped = 128
        start = int(headers.get("Range", "bytes=0-")[6:-1])
        if start and self.resumes:
            rest = page[start:]
            return Response(206, rest, {"Content-Range": f"bytes {start}-{len(page) - 1}/{len(page)}"}, dropped)
        return Response(200, page, None, dropped)

    def __enter__(self):
        return self

    def __exit__(self, *_):
        pass


def release_pages(package, checksum=None, name=ASSET):
    checksum = checksum or hashlib.sha256(package).hexdigest()
    return {
        DOWNLOADS + "SHA256SUMS": f"{'0' * 64}  another-file.tar.gz\n{checksum}  {name}\n".encode(),
        DOWNLOADS + name: package,
    }


class UpdaterCase(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.patch(PATHS, "homePathOverride", str(self.folder))
        self.patch(updater, "lock_directory", lambda: str(self.folder))
        self.patch(updater, "sleep", lambda seconds: (updater.check_cancelled(), time.sleep(min(seconds, 0.02))))

    def patch(self, target, name, value, **options):
        patcher = mock.patch.object(target, name, value, **options)
        patcher.start()
        self.addCleanup(patcher.stop)


class CheckTests(UpdaterCase):
    def check(self, status=200, **payload):
        body = json.dumps({"tag_name": f"v{NEW}", "body": "- Faster\n  downloads", **payload}).encode()
        github = GitHub({updater.LATEST_RELEASE_API: Response(status, body)})
        return updater.check(github), github

    def test_newer_release_is_offered_and_remembered(self):
        self.assertTrue(updater.check_due())
        release, _ = self.check()
        self.assertEqual(release, updater.Release(NEW, "• Faster downloads"))
        self.assertEqual(updater.known_release(), release)
        self.assertFalse(updater.check_due())

    def test_same_or_older_release_is_not_offered(self):
        for version in (updater.current_version(), "2020.1.1.0"):
            with self.subTest(version=version):
                self.assertIsNone(self.check(tag_name=f"v{version}")[0])
                self.assertIsNone(updater.known_release())

    def test_versions_compare_by_number(self):
        self.patch(updater.printf, "VERSION", "2026.9.30.9")
        self.assertTrue(updater.is_newer("2026.10.1.0"))
        self.assertTrue(updater.is_newer("2026.9.30.10"))
        for version in ("2026.9.30.9", "2026.9.4.0", "", "latest", "../../2099.1.1.0", "2099.1.1.0\n", None):
            self.assertFalse(updater.is_newer(version), version)

    def test_unusable_answers_are_errors(self):
        for payload in ({"tag_name": NEW}, {"tag_name": "v1"}, {"tag_name": None}, {"draft": True},
                        {"prerelease": True}, {"tag_name": f"v{NEW}/../x"}):
            with self.subTest(payload=payload), self.assertRaises(updater.UpdateError):
                self.check(**payload)
        for page in (Response(200, b"<html>"), Response(200, b"[]"), Response(500), Response(403),
                     requests.ConnectionError("offline")):
            with self.assertRaises(updater.UpdateError):
                updater.check(GitHub({updater.LATEST_RELEASE_API: page}))
        self.assertTrue(updater.check_due(), "a failed check must not count as today's check")

    def test_damaged_or_future_state_only_causes_another_check(self):
        for text in ("", "[]", "{", '{"checked_at": "soon", "version": 5}', '{"checked_at": 99999999999}',
                     '{"checked_at": true}'):
            Path(updater._state_path()).write_text(text)
            self.assertTrue(updater.check_due(), text)
            self.assertIsNone(updater.known_release())

    def test_notes_become_plain_text(self):
        notes = updater.plain_notes("<!-- release-title: X -->\n- **Bold** and `code`\n  wrapped\n- A [link](https://x.y)\n\n"
                                    "[Full changes](https://github.com/x/y/compare/a...b)\n")
        self.assertEqual(notes, "• Bold and code wrapped\n• A link")

    def test_asset_matches_the_computer(self):
        for platform_name, machine, expected in (
            ("linux", "x86_64", "tidekeeper-Linux-x86_64.tar.gz"), ("linux", "aarch64", "tidekeeper-Linux-arm64.tar.gz"),
            ("darwin", "arm64", "tidekeeper-macOS-arm64.tar.gz"), ("darwin", "x86_64", "tidekeeper-macOS-x86_64.tar.gz"),
            ("win32", "AMD64", "tidekeeper-Windows-x86_64.exe"), ("win32", "ARM64", "tidekeeper-Windows-x86_64.exe"),
            ("linux", "riscv64", None),
        ):
            with mock.patch.object(updater.sys, "platform", platform_name), \
                    mock.patch.object(updater, "_WINDOWS", platform_name == "win32"), \
                    mock.patch.object(updater.platform, "machine", return_value=machine):
                if expected:
                    self.assertEqual(updater.asset_name(), expected)
                else:
                    self.assertRaises(updater.UpdateError, updater.asset_name)

    def test_release_workflow_publishes_the_files_the_app_asks_for(self):
        workflow = Path(__file__).resolve().parents[2] / ".github/workflows/build.yml"
        if not workflow.exists():
            self.skipTest("needs the full repository")
        text = workflow.read_text(encoding="utf-8")
        for name in ("Linux-x86_64", "Linux-arm64", "macOS-x86_64", "macOS-arm64", "Windows-x86_64"):
            self.assertIn(f"asset-name: {name}", text)


class ConnectionTests(UpdaterCase):
    def test_only_github_over_https_is_contacted(self):
        for url in ("http://github.com/x", "https://github.com.evil.example/x", "https://evil.example/github.com",
                    "https://evilgithubusercontent.com/x", "https://user@github.com/x", "https://github.com:8443/x",
                    "file:///etc/passwd", "https://github.com:bad/x"):
            github = GitHub({updater.LATEST_RELEASE_API: Response(302, headers={"Location": url})})
            with self.subTest(url=url), self.assertRaisesRegex(updater.UpdateError, "other than GitHub"):
                updater.check(github)
            self.assertEqual(len(github.requests), 1)

    def test_github_file_host_and_relative_redirects_are_followed(self):
        github = GitHub({"https://github.com/a": Response(302, headers={"Location": "/b"}),
                         "https://github.com/b": Response(302, headers={
                             "Location": "https://release-assets.githubusercontent.com/c?sig=1"}),
                         "https://release-assets.githubusercontent.com/c?sig=1": Response(200, b"ok")})
        self.assertEqual(updater._open(github, "https://github.com/a").body, b"ok")

    def test_endless_redirects_stop(self):
        github = GitHub({"https://github.com/a": Response(302, headers={"Location": "/a"})})
        with self.assertRaisesRegex(updater.UpdateError, "too many times"):
            updater._open(github, "https://github.com/a")

    def test_saved_github_password_is_not_sent(self):
        (self.folder / ".netrc").write_text("machine github.com login me password secret\n")
        session = requests.Session()
        sent = []

        def send(request, **_options):
            sent.append(request)
            response = requests.Response()
            response.status_code, response.request, response.raw = 200, request, io.BytesIO(b"")
            return response

        with mock.patch.dict(os.environ, {"NETRC": str(self.folder / ".netrc")}), \
                mock.patch.object(session, "send", send):
            updater._open(session, "https://github.com/x")
        self.assertNotIn("Authorization", sent[0].headers)


@unittest.skipIf(sys.platform == "win32", "the stand-in app is a shell script; the build tests the real one on Windows")
class StandaloneTests(UpdaterCase):
    def setUp(self):
        super().setUp()
        logging.disable(logging.WARNING)
        self.addCleanup(logging.disable, logging.NOTSET)
        self.home = self.folder / "my apps"
        self.home.mkdir()
        self.app = self.home / "tidekeeper"
        self.app.write_bytes(app_script("2020.1.1.0"))
        self.app.chmod(0o750)
        self.old = self.app.read_bytes()
        self.patch(sys, "frozen", True, create=True)
        self.patch(sys, "executable", str(self.app))
        self.patch(updater, "asset_name", lambda: ASSET)
        self.release = updater.Release(NEW)

    def prepare(self, package=None, github=None, progress=None, **pages):
        package = package if package is not None else archive(app_script())
        self.github = github or GitHub(release_pages(package, **pages))
        staged = updater.prepare(self.release, progress, self.github)
        self.addCleanup(staged.lock.release)
        return staged

    def assert_untouched(self):
        self.assertEqual(self.app.read_bytes(), self.old)
        self.assertEqual([path.name for path in self.home.iterdir()], ["tidekeeper"])
        # The next attempt is not blocked.
        updater._update_lock().acquire(timeout=0).lock.release()

    def assert_refused(self, message, **options):
        with self.assertRaisesRegex(updater.UpdateError, message):
            self.prepare(**options)
        self.assert_untouched()

    def test_update_waits_beside_the_app_until_it_is_installed(self):
        shown = []
        staged = self.prepare(progress=lambda done, total: shown.append((done, total)))
        self.assertEqual(self.app.read_bytes(), self.old)
        self.assertEqual(shown[-1][0], shown[-1][1])
        staged.install()
        staged.release()
        self.assertEqual(self.app.read_bytes(), app_script())
        self.assertEqual(stat.S_IMODE(self.app.stat().st_mode), 0o750)
        updater.clean_up()
        self.assertEqual([path.name for path in self.home.iterdir()], ["tidekeeper"])

    def test_link_to_the_app_keeps_working(self):
        link = self.folder / "shortcut"
        link.symlink_to(self.app)
        with mock.patch.object(sys, "executable", str(link)):
            staged = self.prepare()
            staged.install()
        self.assertTrue(link.is_symlink())
        self.assertEqual(link.read_bytes(), app_script())

    def test_dropped_connections_resume_where_they_stopped(self):
        package = archive(app_script() + os.urandom(2000))
        self.prepare(github=GitHub(release_pages(package), breaks=3))
        ranges = [request.headers.get("Range") for request in self.github.requests if request.url.endswith(ASSET)]
        self.assertEqual(ranges, [None, "bytes=128-", "bytes=256-", "bytes=384-"])

    def test_server_that_cannot_resume_starts_again(self):
        package = archive(app_script() + os.urandom(2000))
        self.prepare(github=GitHub(release_pages(package), breaks=2, resumes=False))

    def test_connection_that_never_recovers_gives_up(self):
        package = archive(app_script() + os.urandom(2000))
        self.assert_refused("kept being interrupted", github=GitHub(release_pages(package), breaks=99))

    def test_short_download_is_not_accepted(self):
        package = archive(app_script())
        pages = release_pages(package)
        pages[DOWNLOADS + ASSET] = Response(200, package[:-10], {"Content-Length": str(len(package))})
        self.assert_refused("kept being interrupted", github=GitHub(pages))

    def test_unverified_downloads_are_refused(self):
        self.assert_refused("does not match the published checksum", checksum="a" * 64)
        self.assert_refused("no verified download", name="tidekeeper-Other.tar.gz")
        self.assert_refused("not available", github=GitHub())

    def test_unexpected_sizes_are_refused(self):
        self.patch(updater, "MAX_DOWNLOAD_BYTES", 50)
        self.assert_refused("unexpected size")

    def test_only_the_expected_program_is_unpacked(self):
        for name, attributes in (("../tidekeeper", {}), ("other", {}), ("/tmp/tidekeeper", {}),
                                 ("tidekeeper", {"type": tarfile.SYMTYPE, "linkname": "/bin/sh"}),
                                 ("tidekeeper", {"type": tarfile.DIRTYPE})):
            with self.subTest(name=name, **attributes):
                self.assert_refused("unexpected contents", package=archive(app_script(), name, **attributes))
        self.assert_refused("could not be unpacked", package=b"not an archive" * 20)

    def test_version_that_does_not_start_is_refused(self):
        for test in ("exit 3", ":", 'printf 2098.1.1.0 > "$2"', "kill -9 $$"):
            with self.subTest(test=test):
                self.assert_refused("did not start", package=archive(app_script(test=test)))
        self.assert_refused("did not start", package=archive(b"\x7fELF not a program"))

    def test_version_that_hangs_is_stopped_and_refused(self):
        self.patch(updater, "SELF_TEST_SECONDS", 0.3)
        child = self.folder / "child"
        self.assert_refused("did not start", package=archive(app_script(
            test=f"sleep 30 & echo $! > '{child}'; wait")))
        with self.assertRaises(ProcessLookupError):
            for _ in range(100):  # the whole process group goes, not only the first process
                os.kill(int(child.read_text()), 0)
                time.sleep(0.02)

    def test_cancelling_leaves_nothing_behind(self):
        cancel = Event()
        with job_context(cancel=cancel), self.assertRaises(DownloadCancelled):
            self.prepare(progress=lambda done, total: cancel.set())
        self.assert_untouched()

    def test_older_and_current_versions_are_never_installed(self):
        for version in ("2020.1.1.0", updater.current_version()):
            self.release = updater.Release(version)
            self.assert_refused("newer than the one you have")

    def test_second_window_cannot_update_at_the_same_time(self):
        self.prepare()
        with self.assertRaisesRegex(updater.UpdateError, "already updating"):
            updater.prepare(self.release, None, self.github)

    @unittest.skipIf(hasattr(os, "geteuid") and os.geteuid() == 0, "root can write anywhere")
    def test_read_only_folder_is_explained_before_downloading(self):
        self.home.chmod(0o500)
        self.addCleanup(self.home.chmod, 0o700)
        self.assert_refused("cannot write to its own folder")
        self.assertEqual(self.github.requests, [])

    def test_file_changed_after_testing_is_not_installed(self):
        staged = self.prepare()
        staged.path.chmod(0o700)
        staged.path.write_bytes(b"something else")
        with self.assertRaisesRegex(updater.UpdateError, "changed on disk"):
            staged.install()
        staged.release()
        self.assert_untouched()

    def test_failed_swap_puts_the_old_app_back(self):
        for windows in (False, True):
            with self.subTest(windows=windows):
                staged = self.prepare()
                replace = os.replace

                def fail(source, target):
                    if Path(source) == staged.path:
                        raise OSError("disk error")
                    replace(source, target)

                with mock.patch.object(updater, "_WINDOWS", windows), \
                        mock.patch.object(updater.os, "replace", fail), self.assertRaises(OSError):
                    staged.install()
                staged.release()
                self.assert_untouched()

    def test_undo_restores_the_old_app(self):
        for windows in (False, True):
            with self.subTest(windows=windows):
                staged = self.prepare()
                with mock.patch.object(updater, "_WINDOWS", windows):
                    staged.install()
                    self.assertEqual(self.app.read_bytes(), app_script())
                    staged.undo()
                staged.release()
                updater.clean_up()
                self.assert_untouched()

    def handover(self, staged):
        staged.install()
        handover = updater.Handover(updater.restart_command(), staged.undo)
        self.addCleanup(updater._kill, handover._process)
        deadline = time.monotonic() + 10
        while (state := handover.state()) == "waiting" and time.monotonic() < deadline:
            time.sleep(0.01)
        return handover, state

    def test_new_version_takes_over_once_its_window_opens(self):
        handover, state = self.handover(self.prepare())
        self.assertEqual((state, handover.state()), ("ready", "ready"))
        self.assertIsNone(handover._process.poll())
        self.assertEqual(self.app.read_bytes(), app_script())

    def test_old_version_returns_when_the_new_window_does_not_open(self):
        self.patch(updater, "HANDOVER_SECONDS", 0.3)
        for ready in ("exit 1", ":"):  # crashes, then hangs
            with self.subTest(ready=ready):
                staged = self.prepare(archive(app_script(ready=ready)))
                handover, state = self.handover(staged)
                self.assertEqual(state, "failed")
                handover.undo()
                staged.release()
                self.assertIsNotNone(handover._process.poll())
                self.assert_untouched()

    def test_cleaning_up_leaves_other_files_alone(self):
        keep = ["tidekeeper-gui", ".tidekeeper-gui-previous-1", ".tidekeeper-queue.json", "music.flac"]
        for name in [*keep, ".tidekeeper-previous-1", ".tidekeeper-update", ".tidekeeper-update.part"]:
            (self.home / name).write_text("x")
        updater.clean_up()
        self.assertEqual({path.name for path in self.home.iterdir()}, {"tidekeeper", *keep})

    def test_cleaning_up_waits_for_an_update_in_another_window(self):
        staged = self.prepare()
        updater.clean_up()
        self.assertTrue(staged.path.exists())

    def test_terminal_update_from_start_to_finish(self):
        github = GitHub({**release_pages(archive(app_script())),
                         updater.LATEST_RELEASE_API: json.dumps({"tag_name": f"v{NEW}"}).encode()})
        with mock.patch.object(updater.requests, "Session", return_value=github):
            result = updater.run_update()
        self.assertTrue(result.ok and result.changed, result.message)
        self.assertIn(NEW, result.message)
        self.assertEqual(self.app.read_bytes(), app_script())
        self.assertEqual([path.name for path in self.home.iterdir()], ["tidekeeper"])

    def test_terminal_update_when_already_current(self):
        github = GitHub({updater.LATEST_RELEASE_API: json.dumps(
            {"tag_name": f"v{updater.current_version()}"}).encode()})
        with mock.patch.object(updater.requests, "Session", return_value=github):
            result = updater.run_update()
        self.assertTrue(result.ok)
        self.assertFalse(result.changed)
        self.assert_untouched()


class EnvironmentTests(UpdaterCase):
    def test_new_process_does_not_inherit_unpacked_files(self):
        inherited = {"_PYI_ARCHIVE_FILE": "x", "_MEIPASS2": "x", "LD_LIBRARY_PATH_ORIG": "x",
                     "QT_PLUGIN_PATH": "/tmp/_MEI1/plugins", updater.READY_VARIABLE: "x",
                     "PATH": os.pathsep.join(("/tmp/_MEI1", "/usr/bin")), "KEEP": "me"}
        with mock.patch.dict(os.environ, inherited, clear=True), \
                mock.patch.object(sys, "frozen", True, create=True), \
                mock.patch.object(sys, "_MEIPASS", "/tmp/_MEI1", create=True):
            self.assertEqual(updater.child_environment({"A": "1"}), {
                "PATH": "/usr/bin", "KEEP": "me", "PYINSTALLER_RESET_ENVIRONMENT": "1", "A": "1"})

    def test_ready_signal_is_sent_once(self):
        report = self.folder / "ready"
        with mock.patch.dict(os.environ, {updater.READY_VARIABLE: str(report)}):
            updater.signal_ready()
            self.assertNotIn(updater.READY_VARIABLE, os.environ)
        self.assertEqual(report.read_text(), updater.current_version())
        updater.signal_ready()

    def test_self_test_only_answers_its_own_option(self):
        self.assertIsNone(updater.run_self_test([]))
        self.assertIsNone(updater.run_self_test(["--link", "x"]))
        report = self.folder / "report"
        with self.assertRaises(RuntimeError):
            updater.run_self_test(["--self-test", str(report)], mock.Mock(side_effect=RuntimeError))
        self.assertFalse(report.exists())
        self.assertEqual(updater.run_self_test(["--self-test", str(report)]), 0)
        self.assertEqual(report.read_text(), updater.current_version())


class TerminalTests(UpdaterCase):
    """What the terminal app says about updates."""

    def setUp(self):
        super().setUp()
        self.patch(updater, "install_kind", lambda: "pip")
        self.patch(tidal_dl.SETTINGS, "checkForUpdates", True)
        self.info = mock.Mock()
        self.patch(tidal_dl.Printf, "info", self.info)

    def test_new_version_is_mentioned_and_checked_once_a_day(self):
        def check(**_options):
            updater._atomicWrite(updater._state_path(), json.dumps({"checked_at": time.time(), "version": NEW}))

        with mock.patch.object(updater, "check", side_effect=check) as asked:
            tidal_dl.notifyUpdate()
            tidal_dl.notifyUpdate()
        asked.assert_called_once()
        self.assertEqual(self.info.call_count, 2)
        self.assertIn(NEW, self.info.call_args.args[0])

    def test_being_offline_is_not_a_problem(self):
        with mock.patch.object(updater, "check", side_effect=updater.UpdateError("offline")):
            tidal_dl.notifyUpdate()
        self.info.assert_not_called()

    def test_checks_can_be_turned_off(self):
        tidal_dl.SETTINGS.checkForUpdates = False
        with mock.patch.object(updater, "check") as check:
            tidal_dl.notifyUpdate()
        check.assert_not_called()

    def test_exit_code_tells_scripts_whether_the_update_worked(self):
        for ok in (True, False):
            with mock.patch.object(updater, "run_update", return_value=updater.UpdateResult(ok, [], "", "x")), \
                    mock.patch.object(tidal_dl.Printf, "success"), mock.patch.object(tidal_dl.Printf, "err"):
                self.assertEqual(tidal_dl.mainCommand([("--update", "")]), 0 if ok else 1)


class PipTests(UpdaterCase):
    def update(self, *results, tested=NEW, version=NEW, has_pip=True):
        commands = []

        def run(command, **_options):
            commands.append(command)
            code, output = results[len(commands) - 1]
            if isinstance(code, Exception):
                raise code
            return mock.Mock(returncode=code, stdout=output)

        with mock.patch.object(updater.subprocess, "run", side_effect=run), \
                mock.patch.object(updater, "_tested_version", return_value=tested), \
                mock.patch.object(updater.importlib.util, "find_spec", return_value=has_pip or None):
            return updater.pip_update(True, version, "tidal_dl.gui_app"), commands

    def test_installs_the_offered_version_with_the_running_python(self):
        result, commands = self.update((0, "installed\n"))
        self.assertTrue(result.ok and result.changed)
        self.assertEqual(commands, [[sys.executable, "-m", "pip", "install", "--upgrade", f"tidekeeper[gui]>={NEW}"]])
        self.assertIn(NEW, result.message)

    def test_reports_when_nothing_changed(self):
        result, _ = self.update((0, ""), tested=updater.current_version(), version="")
        self.assertTrue(result.ok)
        self.assertFalse(result.changed)
        self.assertIn("latest version", result.message)

    def test_broken_version_is_rolled_back(self):
        result, commands = self.update((0, "new\n"), (0, "old\n"), tested="")
        self.assertFalse(result.ok)
        self.assertEqual(commands[1][-1], f"tidekeeper[gui]=={updater.current_version()}")
        self.assertIn("previous version was put back", result.message)

    def test_failed_rollback_says_how_to_recover(self):
        result, _ = self.update((0, ""), (1, "no network"), tested="")
        self.assertIn(f"pip install tidekeeper=={updater.current_version()}", result.message)

    def test_failures_are_reported(self):
        timeout = updater.subprocess.TimeoutExpired([], updater.UPDATE_TIMEOUT_SECONDS)
        for answer, text in (((1, "conflict"), "conflict"), ((OSError("no python"), ""), "no python"),
                             ((timeout, ""), "timed out")):
            result, commands = self.update(answer)
            self.assertFalse(result.ok)
            self.assertIn(text, result.output)
            self.assertEqual(len(commands), 1)

    def test_other_installers_are_explained(self):
        result, commands = self.update(has_pip=False)
        self.assertFalse(result.ok)
        self.assertIn("without pip", result.message)
        self.assertEqual(commands, [])

    def test_source_checkout_is_never_replaced(self):
        self.assertEqual(updater.install_kind(), "source")
        with mock.patch.object(updater.subprocess, "run") as run:
            result = updater.run_update(True)
        self.assertFalse(result.ok)
        self.assertIn("git pull", result.message)
        run.assert_not_called()

    def test_really_starts_the_installed_modules(self):
        self.patch(updater, "sleep", time.sleep)
        self.patch(PATHS, "homePathOverride", None)
        with mock.patch.dict(os.environ, {"PYTHONPATH": str(Path(updater.__file__).parents[1])}):
            self.assertEqual(updater._tested_version([sys.executable, "-m", "tidal_dl"]), updater.current_version())

    def test_restart_keeps_a_custom_config_folder(self):
        self.assertEqual(updater.restart_command()[-3:], ["-c", str(self.folder), "--gui"])


if __name__ == "__main__":
    unittest.main()
