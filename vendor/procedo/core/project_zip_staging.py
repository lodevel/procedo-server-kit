"""The import's staging folders in this PC's import area (:func:`project_local_state.imports_root`):
each made with a live marker, dropped when its import is done, and swept at the next start when
the import that made it is gone (``docs/plans/project_zip.md``, doubt 45).

An import unpacks the zip's project into a folder of its own, named by a random id (``<id>``:
nothing the zip says names a folder on this PC), and first writes beside it its marker,
``<id>.live``: the pid of the process importing and that pid's start time, as ``temp_root`` names
its roots (:mod:`process_alive`). The marker is beside the folder, never in it: the folder is the
project the Move takes to its place. It is written before its folder is made and removed after
its folder is gone, so a folder of a live import always has one.

A killed import leaves both. :func:`sweep`, run with ``temp_root``'s start-up sweep on a worker,
removes a folder whose marker names a process that is gone (a dead pid, or a pid reused since),
and a folder with no marker. A marker that cannot be read, a pid Windows will not open, or a live
pid whose start time cannot be read keeps its folder: a wrong guess costs one folder, never a
running import's. Deep paths are removed through :func:`paths.long_form`.
"""

from __future__ import annotations

import logging
import os
import re
import uuid
from contextlib import suppress
from pathlib import Path

from . import evidence_store_fs, project_local_state
from .evidence_store import within_folder
from .paths import is_link, long_form, rmtree
from .process_alive import pid_alive, start_time

log = logging.getLogger(__name__)

#: A staging folder's name: the random id :func:`make` gives it.
_ID = re.compile(r"[0-9a-f]{32}", re.ASCII)
#: Its marker's name beside it: ``<id>.live``.
LIVE = ".live"
#: A marker's text: ``<pid> <start time>``.
_MARK = re.compile(r"(\d+) (\d+)", re.ASCII)


def marker_of(staging: Path) -> Path:
    """The live marker of the staging folder *staging*, beside it."""
    return staging.with_name(staging.name + LIVE)


def make() -> Path:
    """A new, empty staging folder in this PC's import area, its live marker written first."""
    root = project_local_state.imports_root()
    root.mkdir(parents=True, exist_ok=True)
    staging = root / uuid.uuid4().hex
    if not within_folder(staging, root):
        raise OSError(f"{staging} is not in this PC's import area")
    pid = os.getpid()
    marker = marker_of(staging)
    marker.write_text(f"{pid} {start_time(pid) or 0}", encoding="ascii")
    try:
        staging.mkdir()
    except BaseException:
        marker.unlink(missing_ok=True)
        raise
    return staging


def drop(staging: Path) -> None:
    """The staging folder removed, then its marker, once the project is at its place or the
    import stopped (re-proved at the call: a folder of this PC's import area, not a link). A
    folder that cannot be removed keeps its marker, said in the log; the next start's sweep
    takes both once this process is gone."""
    root = project_local_state.imports_root()
    if not _ID.fullmatch(staging.name) or not within_folder(staging, root):
        return
    if staging.exists() and not is_link(staging):
        try:
            rmtree(long_form(staging))
        except OSError:
            log.warning("The import's staging folder %s was kept", staging, exc_info=True)
            return
    marker_of(staging).unlink(missing_ok=True)


def sweep() -> None:
    """Remove the staging folders no running import uses, and the markers of the dead imports
    whose folder is gone already (the module's rule). On a worker: it reads and deletes."""
    root = project_local_state.imports_root()
    try:
        if is_link(root) or evidence_store_fs.is_remote_root(root):
            return  # on a share, a pid dead here may be another PC's import
        entries = list(root.iterdir())
    except OSError:
        return
    names = {entry.name for entry in entries}
    for entry in entries:
        try:
            _sweep_one(entry, names)
        except Exception:  # one odd entry must not stop the sweep of the others
            log.exception("import staging sweep skipped %s", entry)


def _sweep_one(entry: Path, names: set[str]) -> None:
    if entry.name.endswith(LIVE):
        staging = entry.name[: -len(LIVE)]
        if _ID.fullmatch(staging) and staging not in names and _gone(entry) is True:
            entry.unlink(missing_ok=True)  # its folder went, the marker stayed (a kill between)
        return
    if not _ID.fullmatch(entry.name) or is_link(entry) or not entry.is_dir():
        return
    marker = marker_of(entry)
    gone = _gone(marker) if marker.name in names else True
    if gone is not True:
        return
    rmtree(long_form(entry), ignore_errors=True)
    if not entry.exists():
        with suppress(FileNotFoundError):
            marker.unlink()


def _gone(marker: Path) -> bool | None:
    """Whether the process the marker names is gone: ``True`` (a dead pid, or a pid that started
    again since), ``False`` (alive), ``None`` when the marker cannot be read (kept, the safe
    way)."""
    try:
        found = _MARK.fullmatch(marker.read_text(encoding="ascii").strip())
    except (OSError, ValueError):
        return None
    if found is None:
        return None
    pid, started = int(found[1]), int(found[2])
    # A pid Windows will not open, or a live one whose start time cannot be read now (0) or
    # could not be when the marker was written (0), keeps its folder, as temp_root keeps a root.
    now = start_time(pid)
    if now is None:
        return False
    return not (pid_alive(pid) and (started == 0 or now in (started, 0)))
