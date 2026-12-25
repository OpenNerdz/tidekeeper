"""Update a packaged Tidekeeper with the packaged files about to be released.

Build scripts/update_e2e_app.py with the same PyInstaller options as the desktop
app, then run:

    python scripts/update_e2e.py --old dist/update-e2e --gui dist/tidekeeper-gui --terminal dist/tidekeeper
"""
import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tidal_dl import updater  # noqa: E402

WINDOWS = sys.platform == "win32"
SUFFIX = ".exe" if WINDOWS else ""


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def wait_for(condition, message, seconds=60):
    deadline = time.monotonic() + seconds
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError(message)
        time.sleep(0.2)


def stop(app):
    """Stop the updated app, which nobody waits for. Its file name is unique to this run."""
    if WINDOWS:
        subprocess.run(["taskkill", "/F", "/T", "/IM", app.name], capture_output=True)
    else:
        subprocess.run(["pkill", "-TERM", "-f", str(app)], capture_output=True)
        time.sleep(2)


def self_test(command, folder, env=None):
    report = folder / f"report-{time.monotonic_ns()}"
    subprocess.run([str(command), "--self-test", str(report)], check=True, timeout=120, env=env,
                   stdin=subprocess.DEVNULL)
    return report.read_text(encoding="utf-8")


def run(mode, old, new, root):
    folder, apps, home, temporary = (root / mode / name for name in ("github", "my apps", "home", "tmp"))
    for path in (folder, apps, home, temporary):
        path.mkdir(parents=True)
    app = apps / f"tidekeeper-e2e-{mode}-{os.getpid()}{SUFFIX}"
    shutil.copy2(old, app)
    package = old if mode == "broken" else new

    # Package the new version the way the release workflow does.
    name = updater.asset_name("tidekeeper-gui")
    if WINDOWS:
        shutil.copy2(package, folder / name)
    else:
        with tarfile.open(folder / name, "w:gz", compresslevel=1) as bundle:
            bundle.add(package, "tidekeeper-gui")
    version = updater.current_version()
    (folder / "version").write_text(version, encoding="utf-8")
    (folder / "SHA256SUMS").write_text(f"{digest(folder / name)}  {name}\n", encoding="utf-8")
    (folder / "latest").write_text(json.dumps({"tag_name": f"v{version}", "body": "- Test"}), encoding="utf-8")

    env = {**os.environ, "TIDEKEEPER_E2E_FOLDER": str(folder), "TIDEKEEPER_E2E_MODE": mode,
           "TIDEKEEPER_GUI_DEMO": "1", "HOME": str(home), "XDG_CONFIG_HOME": str(home),
           "XDG_STATE_HOME": str(home), "LOCALAPPDATA": str(home),
           "TMPDIR": str(temporary), "TEMP": str(temporary), "TMP": str(temporary)}
    started = time.monotonic()
    try:
        output = subprocess.run([str(app)], env=env, timeout=240, stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        result = (folder / "result").read_text(encoding="utf-8") if (folder / "result").exists() else "nothing"
        text = output.stdout.decode(errors="replace")
        assert output.returncode == 0, f"{mode}: exit {output.returncode}, {result}\n{text[-2000:]}"
        assert "Traceback" not in text, f"{mode}: {text[-2000:]}"
        expected = old if mode == "broken" else new
        assert digest(app) == digest(expected), f"{mode}: the wrong version is installed"
        if mode == "broken":
            assert "did not open" in result, result
        elif mode == "restart":
            # The new version removes the old one itself, which shows that it is running.
            wait_for(lambda: [path.name for path in apps.iterdir()] == [app.name],
                     f"the new version did not tidy up: {[path.name for path in apps.iterdir()]}")
        if mode != "broken":
            assert self_test(app, folder) == version
    finally:
        stop(app)
    return f"{mode}: passed in {time.monotonic() - started:.0f} s"


def main():
    parser = argparse.ArgumentParser()
    for name in ("old", "gui", "terminal"):
        parser.add_argument(f"--{name}", type=Path, required=True)
    options = parser.parse_args()
    old, gui, terminal = (path.resolve().with_suffix(SUFFIX) for path in (options.old, options.gui, options.terminal))
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as root, ThreadPoolExecutor(3) as pool:
        root = Path(root)
        for path in (terminal, gui):
            assert self_test(path, root) == updater.current_version(), path.name
        print("Both apps pass their start-up test")
        # Report every outcome before failing, so one problem does not hide another.
        runs = [pool.submit(run, mode, old, gui, root) for mode in ("restart", "close", "broken")]
        problems = [str(done.exception()) for done in runs if done.exception()]
        for done in runs:
            if not done.exception():
                print(done.result())
        if problems:
            raise SystemExit("\n\n".join(problems))


if __name__ == "__main__":
    main()
