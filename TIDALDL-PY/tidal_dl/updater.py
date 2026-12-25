#!/usr/bin/env python
# -*- encoding: utf-8 -*-
"""Find, verify and install new Tidekeeper versions.

Standalone apps are one executable. A new version is downloaded next to the
running one, checked against the release's published checksum, and started once
as a test. Only then does it replace the old file. The running app keeps reading
its own executable, so the swap waits until the app restarts or closes.

pip installs update through pip, and go back to the old version if the new one
does not start.
"""
from __future__ import annotations

import ctypes
import errno
import hashlib
import importlib.metadata
import importlib.util
import json
import logging
import os
import platform
import re
import secrets
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
import time
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import requests
from filelock import FileLock, Timeout as LockTimeout

from . import printf
from .http import response_bytes
from .paths import PATHS
from .runtime import check_cancelled, lock_directory, sleep
from .settings import _atomicWrite

REPOSITORY = "OpenNerdz/tidekeeper"
PROJECT_URL = f"https://github.com/{REPOSITORY}"
RELEASES_URL = f"{PROJECT_URL}/releases/latest"
LATEST_RELEASE_API = f"https://api.github.com/repos/{REPOSITORY}/releases/latest"
# Published on PyPI: https://pypi.org/project/tidekeeper/
PACKAGE_NAME = "tidekeeper"
# Which release file this process is. The desktop app's entry point changes it.
APP = "tidekeeper"

UPDATE_TIMEOUT_SECONDS = 600
CHECK_INTERVAL_SECONDS = 24 * 60 * 60
SELF_TEST_SECONDS = 120
HANDOVER_SECONDS = 120
DOWNLOAD_ATTEMPTS = 5
MAX_DOWNLOAD_BYTES = 512 * 1024 * 1024
MAX_EXECUTABLE_BYTES = 1024 * 1024 * 1024
CHUNK_SIZE = 256 * 1024
READY_VARIABLE = "TIDEKEEPER_READY_FILE"
SELF_TEST_OPTION = "--self-test"

_VERSION = re.compile(r"\d{4}\.\d{1,2}\.\d{1,2}\.\d{1,6}")
_WINDOWS = sys.platform == "win32"
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


class UpdateError(Exception):
    """An update stopped. The message is written for the user."""


@dataclass(frozen=True)
class Release:
    version: str
    notes: str = ""


@dataclass
class UpdateResult:
    ok: bool
    command: list[str]
    output: str
    summary: str = ""
    # Whether the files behind this process were replaced.
    changed: bool = False

    @property
    def message(self) -> str:
        return self.summary or ("Tidekeeper update completed. Restart Tidekeeper to use the updated version."
                                if self.ok else "Tidekeeper update failed.")


# --------------------------------------------------------------------------- #
# Versions and install types
# --------------------------------------------------------------------------- #

def current_version() -> str:
    return printf.VERSION


def version_key(version: str) -> tuple[int, ...]:
    if not isinstance(version, str) or not _VERSION.fullmatch(version):
        raise ValueError(f"Invalid version: {version!r}")
    return tuple(int(part) for part in version.split("."))


def is_newer(version: str) -> bool:
    try:
        return version_key(version) > version_key(current_version())
    except ValueError:
        return False


def is_standalone_build() -> bool:
    return bool(getattr(sys, "frozen", False))


def install_kind() -> str:
    """``standalone``, ``pip``, or ``source`` for a checkout pip must not replace."""
    if is_standalone_build():
        return "standalone"
    package = Path(__file__).resolve().parent
    if (package.parent / "pyproject.toml").exists():
        return "source"
    try:
        installed = importlib.metadata.distribution(PACKAGE_NAME).locate_file(package.name)
        return "pip" if Path(installed).resolve() == package else "source"
    except (importlib.metadata.PackageNotFoundError, OSError):
        return "source"


def asset_name(app: str | None = None) -> str:
    """The release file built for this computer."""
    app = app or APP
    if _WINDOWS:
        # Windows on ARM runs the x86_64 build.
        return f"{app}-Windows-x86_64.exe"
    system = {"linux": "Linux", "darwin": "macOS"}.get(sys.platform)
    machine = {"x86_64": "x86_64", "amd64": "x86_64", "arm64": "arm64", "aarch64": "arm64"}.get(
        platform.machine().lower())
    if not system or not machine:
        raise UpdateError(f"There is no ready-made app for this computer. See {RELEASES_URL}")
    return f"{app}-{system}-{machine}.tar.gz"


# --------------------------------------------------------------------------- #
# Checking for a new version
# --------------------------------------------------------------------------- #

def _state_path() -> str:
    return os.path.join(PATHS.getConfigDirectory(), ".tidekeeper-update.json")


def _read_state() -> dict:
    try:
        state = json.loads(Path(_state_path()).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return state if isinstance(state, dict) else {}


def last_checked() -> float:
    """When GitHub last answered, or 0. A clock set back does not block checks."""
    checked = _read_state().get("checked_at")
    if isinstance(checked, bool) or not isinstance(checked, (int, float)) or not 0 < checked <= time.time() + 60:
        return 0.0
    return float(checked)


def check_due() -> bool:
    return time.time() - last_checked() >= CHECK_INTERVAL_SECONDS


def known_release() -> Release | None:
    """The newer version found by the last check, without using the network."""
    state = _read_state()
    version, notes = state.get("version"), state.get("notes")
    if not isinstance(version, str) or not is_newer(version):
        return None
    return Release(version, notes if isinstance(notes, str) else "")


def plain_notes(markdown) -> str:
    """Release notes as plain text: no links, HTML comments or wrapped lines."""
    text = re.sub(r"<!--.*?-->", "", str(markdown or ""), flags=re.S).replace("\r", "")
    text = re.sub(r"\[Full changes\]\([^)]*\)", "", text)
    text = re.sub(r"!?\[([^\]]*)\]\([^)]*\)", r"\1", text)
    text = re.sub(r"\*\*|`|^#+\s*", "", text, flags=re.M)
    lines = []
    for line in text.split("\n"):
        if re.match(r"\s*[-*] ", line):
            lines.append("• " + line.strip()[2:].strip())
        elif line.strip() and lines and lines[-1]:
            lines[-1] += " " + line.strip()
        else:
            lines.append(line.strip())
    return re.sub(r"\n{2,}", "\n", "\n".join(lines)).strip()[:4000]


def _no_auth(request):
    # Without this, requests would send a github.com login found in ~/.netrc.
    return request


def _allowed(url: str) -> bool:
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    try:
        port = parts.port
    except ValueError:
        return False
    return (parts.scheme == "https" and port in (None, 443) and not parts.username
            and (host in ("api.github.com", "github.com") or host.endswith(".githubusercontent.com")))


def _open(session, url: str, headers=None, timeout=(10, 30)):
    """GET from GitHub over HTTPS, checking every redirect."""
    for _ in range(6):
        if not _allowed(url):
            raise UpdateError("The update was redirected somewhere other than GitHub, so it was stopped.")
        response = session.get(url, stream=True, allow_redirects=False, timeout=timeout, auth=_no_auth,
                               headers={"User-Agent": "Tidekeeper-updater", "Accept-Encoding": "identity",
                                        **(headers or {})})
        if not response.is_redirect:
            return response
        url = urljoin(url, response.headers["Location"])
        response.close()
    raise UpdateError("GitHub redirected the update too many times.")


def _status_error(response) -> UpdateError:
    if response.status_code in (403, 429):
        return UpdateError("GitHub is limiting requests from your network. Try again later.")
    if response.status_code == 404:
        return UpdateError("This version is not available from GitHub. Try again later.")
    return UpdateError(f"GitHub could not provide the update (error {response.status_code}). Try again later.")


def _read(session, url: str, limit: int, label: str, timeout=(10, 30)) -> bytes:
    try:
        with _open(session, url, timeout=timeout) as response:
            if response.status_code != 200:
                raise _status_error(response)
            return response_bytes(response, limit, label)
    except requests.RequestException as error:
        raise UpdateError("Could not reach GitHub. Check your internet connection and try again.") from error
    except ValueError as error:
        raise UpdateError(str(error)) from error


def check(session=None, timeout=(10, 30)) -> Release | None:
    """Ask GitHub for the latest release. Returns it only when it is newer."""
    with (session or requests.Session()) as session:
        body = _read(session, LATEST_RELEASE_API, 2 * 1024 * 1024, "Release information", timeout)
    try:
        payload = json.loads(body)
        tag = payload["tag_name"]
        version_key(tag.removeprefix("v"))
        if not tag.startswith("v") or payload.get("draft") or payload.get("prerelease"):
            raise ValueError(tag)
    except (ValueError, KeyError, TypeError, AttributeError) as error:
        raise UpdateError("GitHub returned release information Tidekeeper does not understand.") from error
    release = Release(tag[1:], plain_notes(payload.get("body")))
    with suppress(OSError):
        _atomicWrite(_state_path(), json.dumps(
            {"checked_at": time.time(), "version": release.version, "notes": release.notes}))
    return release if is_newer(release.version) else None


# --------------------------------------------------------------------------- #
# Processes
# --------------------------------------------------------------------------- #

def child_environment(extra=None) -> dict:
    """The user's environment without this process's unpacked PyInstaller files."""
    bundle = getattr(sys, "_MEIPASS", None)
    environment = {}
    for name, value in os.environ.items():
        if name.startswith("_PYI_") or name in ("_MEIPASS2", "LD_LIBRARY_PATH_ORIG", READY_VARIABLE):
            continue
        if bundle and bundle in value:
            value = os.pathsep.join(part for part in value.split(os.pathsep) if not part.startswith(bundle))
            if not value:
                continue
        environment[name] = value
    if is_standalone_build():
        # Otherwise the new process would reuse this one's unpacked files.
        environment["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
    else:
        # Start the installed package even if the current folder holds another copy.
        environment["PYTHONSAFEPATH"] = "1"
    environment.update(extra or {})
    return environment


def _set_dll_directory(path) -> None:
    if _WINDOWS and is_standalone_build():
        ctypes.windll.kernel32.SetDllDirectoryW(path)


def _spawn(command, extra=None):
    options = {"creationflags": _NO_WINDOW} if _WINDOWS else {"start_new_session": True}
    for attempt in range(20):
        # Children inherit the DLL folder, which belongs to the version being replaced.
        _set_dll_directory(None)
        try:
            return subprocess.Popen(command, env=child_environment(extra), stdin=subprocess.DEVNULL,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **options)
        except OSError as error:
            # Another thread starting ffmpeg can briefly hold a copy of the handle
            # the new file was written with.
            if error.errno != errno.ETXTBSY or attempt == 19:
                raise
            time.sleep(0.1)
        finally:
            _set_dll_directory(getattr(sys, "_MEIPASS", None))


def _kill(process) -> None:
    """Stop a process and its children; a one-file app is always two processes."""
    if process.poll() is None:
        with suppress(OSError, subprocess.SubprocessError):
            if _WINDOWS:
                taskkill = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "taskkill.exe")
                subprocess.run([taskkill, "/PID", str(process.pid), "/T", "/F"], stdin=subprocess.DEVNULL,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30,
                               creationflags=_NO_WINDOW)
            else:
                # Asked nicely first, a one-file app removes its unpacked files.
                os.killpg(process.pid, signal.SIGTERM)
                with suppress(subprocess.TimeoutExpired):
                    process.wait(timeout=5)
                os.killpg(process.pid, signal.SIGKILL)
        with suppress(OSError):
            process.kill()
    with suppress(subprocess.TimeoutExpired):
        process.wait(timeout=10)


def _read_report(path) -> str:
    try:
        return Path(path).read_text(encoding="utf-8").strip()
    except (OSError, ValueError):
        return ""


def _write_report(path) -> None:
    # Appears complete or not at all, because the other process is polling for it.
    temporary = f"{path}.tmp"
    Path(temporary).write_text(current_version(), encoding="utf-8")
    os.replace(temporary, path)


def run_self_test(arguments, probe=None) -> int | None:
    """Handle ``--self-test FILE``: start up, write the version, and exit."""
    if len(arguments) != 2 or arguments[0] != SELF_TEST_OPTION:
        return None
    if probe is not None:
        probe()
    _write_report(arguments[1])
    return 0


def _tested_version(command) -> str:
    """Start a copy of the app in test mode. Returns its version, or "" if it fails."""
    folder = tempfile.mkdtemp(prefix="tidekeeper-test-")
    process = None
    try:
        report = os.path.join(folder, "version")
        process = _spawn([*command, SELF_TEST_OPTION, report])
        deadline = time.monotonic() + SELF_TEST_SECONDS
        while process.poll() is None:
            if time.monotonic() > deadline:
                logging.warning("The new version did not finish its start-up test in time")
                return ""
            sleep(0.1)
        if process.returncode:
            logging.warning("The new version's start-up test failed with code %s", process.returncode)
            return ""
        return _read_report(report)
    except OSError as error:
        logging.warning("The new version could not be started: %s", error)
        return ""
    finally:
        if process is not None:
            _kill(process)
        shutil.rmtree(folder, ignore_errors=True)


class Handover:
    """Start the updated app and find out whether its window opened."""

    def __init__(self, command, undo=None):
        self._undo = undo
        self._folder = tempfile.mkdtemp(prefix="tidekeeper-restart-")
        self._report = os.path.join(self._folder, "ready")
        self._deadline = time.monotonic() + HANDOVER_SECONDS
        self._opened = False
        try:
            self._process = _spawn(command, {READY_VARIABLE: self._report})
        except OSError as error:
            logging.warning("The updated app could not be started: %s", error)
            self._process = None

    def state(self) -> str:
        """``waiting``, ``ready`` or ``failed``."""
        if not self._opened and _read_report(self._report):
            self._opened = True
            shutil.rmtree(self._folder, ignore_errors=True)
        if self._opened:
            return "ready"
        if self._process is None or self._process.poll() is not None or time.monotonic() > self._deadline:
            return "failed"
        return "waiting"

    def undo(self) -> None:
        """Stop the updated app and put the previous version back."""
        if self._process is not None:
            _kill(self._process)
        shutil.rmtree(self._folder, ignore_errors=True)
        if self._undo is not None:
            self._undo()


def signal_ready() -> None:
    """Tell the version that started this one that the window is open."""
    path = os.environ.pop(READY_VARIABLE, "")
    if path:
        with suppress(OSError):
            _write_report(path)


# --------------------------------------------------------------------------- #
# Standalone apps
# --------------------------------------------------------------------------- #

def _executable() -> Path:
    # Update the real file, not a shortcut link that points to it.
    return Path(os.path.realpath(sys.executable))


def _beside(target: Path, role: str) -> Path:
    return target.with_name(f".{target.stem}-{role}{target.suffix}")


def _update_lock() -> FileLock:
    # Taken by a worker thread and released by the window's thread.
    return FileLock(os.path.join(lock_directory(), f"update-{APP}.lock"), thread_local=False)


def _hash_file(path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as source:
        while block := source.read(1024 * 1024):
            digest.update(block)
    return digest.hexdigest()


def _replace(source, target) -> None:
    """os.replace, allowing for virus scanners that briefly hold new files on Windows."""
    for attempt in range(20):
        try:
            return os.replace(source, target)
        except PermissionError:
            if not _WINDOWS or attempt == 19:
                raise
            time.sleep(0.25)


def _remove(path) -> None:
    with suppress(OSError):
        os.remove(path)


@dataclass
class StagedUpdate:
    """A verified, tested new version waiting beside the running app."""

    version: str
    path: Path
    sha256: str
    target: Path
    lock: FileLock = field(repr=False)
    previous: Path | None = None

    def install(self) -> None:
        """Swap the new version in. The old one is kept until the new one has run."""
        if self.previous is not None:
            return
        if _hash_file(self.path) != self.sha256:
            raise UpdateError("The downloaded update changed on disk, so it was not installed.")
        previous = _beside(self.target, f"previous-{secrets.token_hex(4)}")
        if _WINDOWS:
            # A running program can be renamed on Windows, but not overwritten.
            _replace(self.target, previous)
        else:
            try:
                os.link(self.target, previous)
            except OSError:
                shutil.copy2(self.target, previous)
        try:
            _replace(self.path, self.target)
        except OSError:
            if _WINDOWS:
                _replace(previous, self.target)
            else:
                _remove(previous)  # the app itself was never moved
            raise
        self.previous = previous

    def undo(self) -> None:
        if self.previous is None:
            return
        if _WINDOWS:
            # The new version may still be closing, which allows a rename only.
            _replace(self.target, _beside(self.target, f"previous-{secrets.token_hex(4)}"))
        _replace(self.previous, self.target)
        self.previous = None

    def release(self) -> None:
        """Forget this update, removing it if it was never installed."""
        if self.previous is None:
            _remove(self.path)
        self.lock.release()


def _checksum(session, version: str, name: str) -> str:
    sums = _read(session, f"{PROJECT_URL}/releases/download/v{version}/SHA256SUMS", 64 * 1024, "Checksum list")
    found = set()
    for line in sums.decode("utf-8", "replace").splitlines():
        match = re.fullmatch(r"([0-9a-fA-F]{64}) [ *](.+)", line.strip())
        if match and match[2] == name:
            found.add(match[1].lower())
    if len(found) != 1:
        raise UpdateError(f"Version {version} has no verified download for this computer. See {RELEASES_URL}")
    return found.pop()


def _content_range(response) -> tuple[int, int] | None:
    match = re.fullmatch(r"bytes (\d+)-\d+/(\d+)", response.headers.get("Content-Range", ""))
    return (int(match[1]), int(match[2])) if match else None


def _download(session, url: str, path: Path, expected: str, progress=None) -> None:
    """Save url to path, resuming after dropped connections, and check its SHA-256."""
    digest = hashlib.sha256()
    done, total, failures = 0, None, 0
    with open(path, "wb") as output:
        while total is None or done < total:
            check_cancelled()
            try:
                with _open(session, url, {"Range": f"bytes={done}-"} if done else None) as response:
                    span = _content_range(response) if response.status_code == 206 else None
                    if done and span == (done, total):
                        pass
                    elif response.status_code == 200:
                        # A first request, or a server that cannot resume.
                        output.seek(0)
                        output.truncate()
                        digest, done = hashlib.sha256(), 0
                        total = int(response.headers.get("Content-Length") or 0)
                        if not 0 < total <= MAX_DOWNLOAD_BYTES:
                            raise UpdateError("The update has an unexpected size, so it was not installed.")
                    elif response.status_code >= 500 or response.status_code == 429:
                        raise requests.ConnectionError(f"HTTP {response.status_code}")
                    else:
                        raise _status_error(response)
                    for chunk in response.iter_content(CHUNK_SIZE):
                        check_cancelled()
                        done += len(chunk)
                        if done > total:
                            raise UpdateError("The update is larger than expected, so it was not installed.")
                        output.write(chunk)
                        digest.update(chunk)
                        if progress is not None:
                            progress(done, total)
                if done < total:
                    raise requests.ConnectionError("The connection closed early")
            except requests.RequestException as error:
                failures += 1
                if failures >= DOWNLOAD_ATTEMPTS:
                    raise UpdateError("The download kept being interrupted. "
                                      "Check your internet connection and try again.") from error
                sleep(min(2 ** failures, 10))
    if digest.hexdigest() != expected:
        raise UpdateError("The download does not match the published checksum, so it was not installed.")


def _unpack(archive: Path, member_name: str, target: Path) -> str:
    """Copy the one expected program out of the archive. Returns its SHA-256."""
    digest = hashlib.sha256()
    try:
        with tarfile.open(archive, "r:gz") as bundle:
            member = bundle.next()
            if (member is None or member.name != member_name or not member.isreg()
                    or not 0 < member.size <= MAX_EXECUTABLE_BYTES):
                raise UpdateError("The update has unexpected contents, so it was not installed.")
            with bundle.extractfile(member) as source, open(target, "wb") as output:
                while block := source.read(1024 * 1024):
                    check_cancelled()
                    output.write(block)
                    digest.update(block)
                output.flush()
                os.fsync(output.fileno())
    except (tarfile.TarError, EOFError) as error:
        raise UpdateError("The update could not be unpacked, so it was not installed.") from error
    return digest.hexdigest()


def prepare(release: Release, progress=None, session=None) -> StagedUpdate:
    """Download, verify and test a newer version without touching the current one."""
    if not is_newer(release.version):
        raise UpdateError("Tidekeeper only installs versions newer than the one you have.")
    name, target = asset_name(), _executable()
    lock = _update_lock()
    try:
        lock.acquire(timeout=0)
    except LockTimeout:
        raise UpdateError("Another Tidekeeper window is already updating.") from None
    staged, partial = _beside(target, "update"), target.with_name(f".{target.stem}-update.part")
    try:
        try:
            partial.touch()
        except OSError as error:
            raise UpdateError(f"Tidekeeper cannot write to its own folder ({target.parent}). Move the app to a "
                              f"folder you own, or download the new version from {RELEASES_URL}") from error
        with (session or requests.Session()) as session:
            checksum = _checksum(session, release.version, name)
            _download(session, f"{PROJECT_URL}/releases/download/v{release.version}/{name}", partial, checksum,
                      progress)
        if name.endswith(".tar.gz"):
            checksum = _unpack(partial, APP, staged)
            os.chmod(staged, (target.stat().st_mode & 0o777) | 0o500)
        else:
            _replace(partial, staged)
        if _tested_version([str(staged)]) != release.version:
            raise UpdateError("The new version did not start on this computer, so nothing was changed.")
        return StagedUpdate(release.version, staged, checksum, target, lock)
    except BaseException as error:
        _remove(staged)
        lock.release()
        if isinstance(error, OSError):
            raise UpdateError(f"The update could not be saved: {error.strerror or error}") from error
        raise
    finally:
        _remove(partial)


def clean_up() -> None:
    """Remove files left by a finished or interrupted update of this app."""
    if not is_standalone_build():
        return
    target = _executable()
    prefixes = (f".{target.stem}-previous-", f".{target.stem}-update")
    try:
        leftovers = [entry.path for entry in os.scandir(target.parent) if entry.name.startswith(prefixes)]
        if leftovers:
            with _update_lock().acquire(timeout=0):
                for path in leftovers:
                    _remove(path)
    except (OSError, LockTimeout):
        logging.debug("Old update files are still in use")


# --------------------------------------------------------------------------- #
# pip installs
# --------------------------------------------------------------------------- #

def update_target(include_gui: bool = False) -> str:
    return f"{PACKAGE_NAME}[gui]" if include_gui else PACKAGE_NAME


def update_command(include_gui: bool = False, constraint: str = "") -> list[str]:
    return [sys.executable, "-m", "pip", "install", "--upgrade", update_target(include_gui) + constraint]


def _run_pip(command) -> UpdateResult:
    env = os.environ.copy()
    env.setdefault("PIP_DISABLE_PIP_VERSION_CHECK", "1")
    env.setdefault("PIP_NO_INPUT", "1")
    try:
        process = subprocess.run(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            errors="replace",
            env=env,
            check=False,
            timeout=UPDATE_TIMEOUT_SECONDS,
            creationflags=_NO_WINDOW,
        )
    except subprocess.TimeoutExpired:
        return UpdateResult(False, command, f"Update timed out after {UPDATE_TIMEOUT_SECONDS} seconds.")
    except OSError as exc:
        return UpdateResult(False, command, str(exc))
    return UpdateResult(process.returncode == 0, command, process.stdout or "")


def pip_update(include_gui: bool = False, version: str = "", module: str = "tidal_dl") -> UpdateResult:
    """Upgrade with pip, test the result, and go back if it does not start."""
    if importlib.util.find_spec("pip") is None:
        return UpdateResult(False, [], "", "This copy was installed without pip. Update it with the tool you "
                                           "installed it with, such as: uv tool upgrade tidekeeper")
    result = _run_pip(update_command(include_gui, f">={version}" if version else ""))
    if not result.ok:
        return result
    installed = _tested_version([sys.executable, "-m", module])
    if installed and (not version or version_key(installed) >= version_key(version)):
        if installed == current_version():
            result.summary = f"Tidekeeper {installed} is the latest version."
        else:
            result.changed = True
            result.summary = f"Tidekeeper {installed} is installed. Restart Tidekeeper to use it."
        return result
    restored = _run_pip(update_command(include_gui, f"=={current_version()}"))
    result.ok = False
    result.output += restored.output
    result.summary = "The new version did not start on this computer. " + (
        "The previous version was put back." if restored.ok else
        f"Reinstall the previous one with: pip install {PACKAGE_NAME}=={current_version()}")
    return result


# --------------------------------------------------------------------------- #
# Entry points
# --------------------------------------------------------------------------- #

def run_update(include_gui: bool = False, progress=None) -> UpdateResult:
    """Update from the terminal, start to finish."""
    kind = install_kind()
    if kind == "source":
        return UpdateResult(False, [], "", "This copy runs from its source folder. Update it with: git pull")
    if kind == "pip":
        return pip_update(include_gui)
    try:
        release = check()
        if release is None:
            return UpdateResult(True, [], "", f"Tidekeeper {current_version()} is the latest version.")
        staged = prepare(release, progress)
        try:
            staged.install()
        except OSError as error:
            raise UpdateError(f"The update could not be installed: {error.strerror or error}") from error
        finally:
            staged.release()
        if not _WINDOWS and staged.previous is not None:
            _remove(staged.previous)
    except UpdateError as error:
        return UpdateResult(False, [], "", str(error))
    return UpdateResult(True, [], "", f"Tidekeeper {release.version} is installed. "
                                      "Start Tidekeeper again to use it.", changed=True)


def restart_command() -> list[str]:
    """How to start the desktop app again, keeping a custom config folder."""
    if is_standalone_build():
        return [str(_executable())]
    if PATHS.homePathOverride:
        return [sys.executable, "-m", "tidal_dl", "-c", PATHS.homePathOverride, "--gui"]
    return [sys.executable, "-m", "tidal_dl.gui_app"]
