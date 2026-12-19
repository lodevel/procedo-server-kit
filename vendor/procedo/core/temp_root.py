"""The one place the app gets temp space: ``%TEMP%\\Procedo\\<pid>-<start>``.

Each process gets one root, named by its PID and that PID's start time, and every
app temp folder and file is created inside it (``dir=temp_root.root()``). The root
is removed at exit (``QApplication.aboutToQuit`` and ``atexit``); a root left by a
process that died without exiting is swept at the next Bench or Studio start. The
start time tells a dead process's root from a live one that reused its PID. The same
start-up sweep removes the temps a killed ``atomic_write`` left in the app-data folders, and the
staging folders a killed project zip import left in this PC's import area
(:func:`project_zip_staging.sweep`).
"""

from __future__ import annotations

import atexit
import logging
import os
import re
import tempfile
import threading
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path

from . import app_identity, atomic_write, project_local_state, project_zip_staging, workers
from .paths import long_form, rmtree
from .process_alive import pid_alive, start_time

log = logging.getLogger(__name__)

_NAME = re.compile(r"(\d+)-(\d+)", re.ASCII)
_root: Path | None = None
_root_lock = threading.Lock()
_before_remove: list[Callable[[], None]] = []


def before_remove(hook: Callable[[], None]) -> None:
    """Run ``hook`` first whenever :func:`remove` runs: whatever holds a file in the
    root (an engine process) must let go before the root can be deleted."""
    _before_remove.append(hook)


def base() -> Path:
    """The app's temp space: every process's root is a folder of it."""
    return Path(tempfile.gettempdir()) / app_identity.DATA_DIR_NAME


def root() -> Path:
    """This process's temp root, created on first use (and again after :func:`remove`); its
    name worked out once, however many workers ask for it first at once."""
    global _root
    with _root_lock:
        if _root is None:
            pid = os.getpid()
            _root = base() / f"{pid}-{start_time(pid)}"
    _root.mkdir(parents=True, exist_ok=True)
    return _root


def remove() -> None:
    """Delete this process's root and everything in it. A file still held open by
    the process stays; the next start's sweep takes it."""
    for hook in _before_remove:
        with suppress(Exception):
            hook()
    if _root is not None:  # the long form: a scratch below it may pass 260 characters
        rmtree(long_form(_root), ignore_errors=True)
        with suppress(OSError):  # the shared folder goes with the last root in it
            _root.parent.rmdir()


def sweep() -> None:
    """Delete the roots of processes that are gone: a dead PID, or a PID reused since."""
    try:
        entries = list(base().iterdir())
    except OSError:
        return
    for entry in entries:
        try:
            match = _NAME.fullmatch(entry.name)
            if match is None:
                continue
            pid, started = int(match[1]), int(match[2])
            # A PID Windows will not open, or a live one whose start time cannot be read
            # (0), keeps its root: a wrong guess here costs one folder, never a deletion.
            start = start_time(pid)
            if start is None or (pid_alive(pid) and start in (started, 0)):
                continue
            rmtree(long_form(entry), ignore_errors=True)  # refuses a link or junction itself
        except Exception:  # one odd entry must not stop the sweep of the others
            log.exception("temp root sweep skipped %s", entry)


def _sweep_leftovers() -> None:
    sweep()
    try:
        for folder in project_local_state.app_data_folders():
            atomic_write.sweep_stale_temps(folder)
    except Exception:  # logged, never a thread that died without a word
        log.exception("app-data temp sweep failed")
    try:
        project_zip_staging.sweep()
    except Exception:
        log.exception("import staging sweep failed")


def start(app) -> workers.Job:
    """At Bench or Studio start: sweep the leftovers in the background (a dead root may
    hold a 1 GB template copy) and remove this process's root when the app quits."""
    sweep = workers.submit(_sweep_leftovers, name="temp-root-sweep")
    app.aboutToQuit.connect(remove)
    return sweep


atexit.register(remove)
