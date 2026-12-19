"""Global application settings — operator management, serial history, export folder.

Settings are stored in a single JSON file at:

- **Windows**: ``%APPDATA%/Procedo/app_settings.json``
- **Unix**:    ``~/.config/Procedo/app_settings.json``

The file contains:

- ``operators``          – list of known operator names
- ``current``            – currently selected operator (or *None*)
- ``serial_history``     – last 20 boards entered, by their key (``evidence_board``)
- ``last_export_folder`` – most-recently used export directory
- ``default_config``     – name of the default customer config (or *None*)
- ``recent_projects``    – last 10 project folder paths opened
- ``theme``              – application theme id (``original`` by default)
- ``layout``             – application layout id (``classic`` by default)
- ``indicators``         – passive status indicator style (``classic`` by default)
- ``max_venvs``          – shared Python environments kept on this PC (5 by default)
- ``_written``           – the writer's stamp: the queued changes of this process it holds

A process reads the file once and keeps it in memory (:func:`load_app_settings`): its own writes
refresh that copy, and :func:`_watch` reads the file again when another process changed it.

This module is intentionally free of any project-model or config-manager
imports so that both of those higher-level modules can depend on it without
circular imports.
"""

from __future__ import annotations

import copy
import hashlib
import json
import logging
import os
import secrets
import socket
import stat
import threading
import time
from collections.abc import Callable, Iterator
from concurrent.futures import Future
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import app_identity, atomic_write, log_share, workers
from .app_settings_keys import (  # noqa: F401  (the keys' table, read through this module too)
    DEFAULT_MAX_VENVS,
    EXPORT_PREVIEW_PANE,
    FILLED,
    HISTORY,
    KEPT,
    KEYS,
    OWNED,
    PREFERENCE,
    RUN_SIDE_PANE,
    STAMP,
    STUDIO_SIDE_PANE,
    Key,
    default,
    fits,
    typed_keys,
)

logger = logging.getLogger(__name__)

#: A change of the settings file: applied to what it holds, ``False`` when nothing changed.
Change = Callable[[dict[str, Any]], Any]

#: The one lane that writes the settings file, every write in the order it was asked: two
#: never lose each other's change, and the GUI thread never waits for one (an fsync, a rename
#: retried while Windows refuses it). Waited out at exit, so a write asked is never lost with it.
_writer = workers.Lane("settings-write", kept_at_exit=True)
#: The changes :func:`queue_update` was asked and the writer has not written yet, oldest first,
#: each with its number: :func:`load_app_settings` applies them, so a read sees a change the
#: moment it is asked.
_queued: list[tuple[int, Change]] = []
_asked = 0  # the number of the last change queued
_queued_lock = threading.Lock()  # held for the list alone, never for a read or a write
_PROCESS = secrets.token_hex(8)  # a process id is reused by a later process: never this one
#: The key the writer stamps in the file (:data:`app_settings_keys.STAMP`).
_STAMP = STAMP
_DEFAULTS = FILLED


@dataclass(frozen=True)
class _Copy:
    """The settings file as this process last read or wrote it: every read is served from it
    (forms read the settings at each keystroke; a read of the file costs a share's delay on a
    roaming profile)."""

    path: Path  # the file it is a copy of (a test points the folder elsewhere)
    data: dict[str, Any]  # never changed once kept: a read copies it
    seen: tuple[int, int] | None  # the file's (mtime, size) when read; None: look again


_known: _Copy | None = None
#: Held for a read or a write of the file and the copy it leaves, so the copy kept is always the
#: file's latest; never by a read of the copy (the GUI thread waits for no write).
_file_lock = threading.RLock()
_WATCH_S = 1.0  # how often :func:`_watch` looks at the file
_watching = False
_on_outside_change: list[Callable[[], Any]] = []  # :func:`on_outside_change`
_private: set[Path] = set()  # the settings folders made and made private already
#: The pauses after which the writer reads again a settings file it could not read (0.75 s in
#: all: a scanner holds a file for a moment), before it refuses the change.
_READ_AGAIN = (0.05, 0.1, 0.2, 0.4)
#: Why a change was refused: said where a failed save is said (``Not saved: …``, the log).
UNREADABLE = "the settings file {path} cannot be read, so it was left as it is"


class SettingsUnreadable(OSError):
    """The settings file is there and cannot be read: the writer writes nothing over it."""


class SettingsBusy(OSError):
    """Another Procedo program kept the settings file to itself: nothing was written."""


#: What :class:`SettingsBusy` says where a failed save is said (``Not removed: …``, the log).
BUSY = "another Procedo program is using the settings file; try again in a moment"


# ---------------------------------------------------------------------------
# Path helpers
# ---------------------------------------------------------------------------


def get_app_data_dir() -> Path:
    """Get the application data directory for storing global settings (made once per process:
    every read of the settings names it)."""
    app_dir = app_identity.roaming_data_dir()
    if app_dir in _private:
        return app_dir
    app_dir.mkdir(parents=True, exist_ok=True)
    if os.name != "nt" and stat.S_IMODE(app_dir.stat().st_mode) != 0o700:
        # This directory holds evidence-store credentials: this account alone.
        app_dir.chmod(0o700)
    _private.add(app_dir)
    return app_dir


def get_app_settings_file() -> Path:
    """Get the path to the application settings file."""
    return get_app_data_dir() / "app_settings.json"


# ---------------------------------------------------------------------------
# Load / Save
# ---------------------------------------------------------------------------


def load_app_settings() -> dict[str, Any]:
    """The application settings, a copy the caller may change: the file as this process keeps
    it (:class:`_Copy`, read from disk once), with the changes still queued for it applied.

    Returns:
        Dict with keys: 'operators' (list), 'current' (str or None),
        'serial_history' (list), 'last_export_folder' (str or None),
        'default_config' (str or None)
    """
    with _queued_lock:  # taken before the copy: a change written meanwhile is in both
        queued = list(_queued)
    data = copy.deepcopy(_current().data)
    held = _held(data.pop(_STAMP, None))
    for number, change in queued:
        if number > held:  # one the file already holds is never applied again
            try:
                change(data)
            except Exception:  # noqa: BLE001 — a faulty change never breaks a read; the writer says it
                logger.debug(
                    "a queued settings change could not be applied to a read", exc_info=True
                )
    return typed_keys(data)


def typed(key: str, kind: type, default: Any, data: dict[str, Any] | None = None) -> Any:
    """The setting *key* when it holds a *kind* (a bool is never an int), else *default*; read
    from *data* when given (a change the writer applies), else from :func:`load_app_settings`."""
    value = (data if data is not None else load_app_settings()).get(key)
    if isinstance(value, bool) and kind is not bool:
        return default
    return value if isinstance(value, kind) else default


def strings(key: str) -> list[str] | None:
    """The setting *key*'s strings when it holds a list, else ``None``."""
    value = typed(key, list, None)
    return None if value is None else [s for s in value if isinstance(s, str)]


def _held(stamp: Any) -> int:
    """The number of the last queued change of this process the file holds (:data:`_STAMP`);
    0 when another process wrote it last, or none did: every change still queued is applied
    then. If another process wrote just after this writer wrote some of them, those are applied
    again, and a sequence of changes applied twice can give a wrong value (``alice``→``bob``
    then ``carol``→``alice`` gives ``bob``). That needs the other process to write in the short
    time between this writer's write and the read after it (about one write): rare, accepted."""
    return stamp[1] if isinstance(stamp, list) and stamp[:1] == [_PROCESS] else 0


def _current() -> _Copy:
    """The copy of the settings file named now: read once, when the process has none of it (its
    signature first, so a change landing during the read is read again at the watch's look). A
    file that cannot be read gives the defaults, kept with no signature: the watch's next look
    reads it again (a scanner holding it, another program replacing it at that moment)."""
    path = get_app_settings_file()
    known = _known
    if known is not None and known.path == path:
        return known
    with _file_lock:
        known = _known
        if known is None or known.path != path:
            seen = _signature(path)
            try:
                data = _parsed(path)
            except (OSError, ValueError) as e:
                logger.warning("Could not read app settings (%s); using defaults: %s", path, e)
                data, seen = {}, None
            known = _keep(_Copy(path, _filled(data), seen))
    return known


def _keep(kept: _Copy) -> _Copy:
    """*kept* as the process's copy (under :data:`_file_lock`), and the watch started once:
    whether the first copy came from a read or from a write."""
    global _known, _watching
    _known = kept
    if not _watching:
        _watching = True
        threading.Thread(target=_watch, name="settings-watch", daemon=True).start()
    return kept


def _signature(path: Path) -> tuple[int, int] | None:
    try:
        found = os.stat(path)
    except OSError:
        return None
    return found.st_mtime_ns, found.st_size


def _watch() -> None:
    """The settings-watch thread: every :data:`_WATCH_S`, the copy read again when the file
    changed under it (another process wrote it: Studio, a second window, a hand edit). This
    process's own writes refresh the copy themselves (:func:`save_app_settings`)."""
    while True:
        time.sleep(_WATCH_S)
        try:
            _look()
        except Exception:  # noqa: BLE001 — the watch outlives anything one look meets
            logger.exception("The settings watch could not look at the file")


def _look() -> None:
    """One look of the watch: the file's signature taken without the lock (a stat on a share is
    a round trip the writer must not wait behind), the file read under it only when it changed
    and no write replaced the copy meanwhile. A file that cannot be read (a scanner holding it,
    half written by another program) keeps the last good copy and is tried again next look."""
    known = _known
    if known is None:
        return
    seen = _signature(known.path)
    if seen == known.seen:
        return
    with _file_lock:
        if _known is not known:  # a write or a read kept a newer copy meanwhile
            return
        try:
            data = _parsed(known.path)
        except (OSError, ValueError) as e:
            logger.debug("The settings file %s could not be read again: %s", known.path, e)
            return
        _keep(_Copy(known.path, _filled(data), seen))
    for call in _on_outside_change:
        call()


def on_outside_change(call: Callable[[], Any]) -> None:
    """*call()* on the settings-watch thread each time the watch read the file again (another
    process changed it): what this process keeps of a setting the other app changes follows it
    from there. *call* returns at once (work it starts goes to a worker)."""
    _on_outside_change.append(call)


def _parsed(path: Path) -> dict[str, Any]:
    """What the settings file *path* holds (``{}`` when there is none); raises ``OSError`` or
    ``ValueError`` when it cannot be read or does not hold a JSON object."""
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return {}
    if not isinstance(data, dict):
        raise ValueError("not a JSON object")
    return data


def _filled(data: dict[str, Any]) -> dict[str, Any]:
    """*data* with each declared key of the right type (:func:`typed_keys`) and every key of
    :data:`_DEFAULTS` it lacks."""
    typed_keys(data)
    for key, value in _DEFAULTS.items():
        data.setdefault(key, copy.deepcopy(value))
    return data


def save_app_settings(data: dict[str, Any]) -> None:
    """Write the settings file atomically, and RAISE when it cannot be written.

    This file stopped being only conveniences: it holds, since slice 5a-3, evidence-store
    credentials. The previous implementation truncated the real file and wrote into it,
    so a full disk or a kill mid-write left a truncated file whose next load silently
    returned bare defaults: no default evidence root, no recent projects, no
    operators. It also swallowed the error, so saving a credential could report
    success having stored nothing.

    Through :func:`atomic_write.write_text`: a reader sees the old file or the new one
    and never a half-written one, and a rename Windows refuses for a moment is retried.
    Only the writer calls it (:func:`update_app_settings`, :func:`queue_update`). What it wrote
    is the process's copy from then on (:class:`_Copy`), read again at the watch's next look in
    case another process wrote just after it.
    """
    path, text = get_app_settings_file(), json.dumps(data, indent=2)
    mode = 0o600 if os.name != "nt" else None  # it may hold a secret: this account alone
    with _file_lock:
        atomic_write.write_text(path, text, mode=mode)
        _keep(_Copy(path, _filled(json.loads(text)), None))  # what a read of it gives


def update_app_settings(change: Change) -> bool:
    """Re-read the file, apply *change* to it, write it back atomically, and RAISE when it cannot
    be written; ``False`` when *change* said nothing changed (nothing is written then). For a
    setting whose caller must know it was stored: a credential, a server list. It waits for the
    writer, after the changes queued before it; a setter nobody waits for is queued
    (:func:`queue_update`).

    The lost-update fix. Every setter used to load a copy, sit on it while a window
    stayed open, then write the WHOLE file back — so the last writer erased whatever
    another window had saved meanwhile: a credential saved in one window vanished
    when another saved a theme, with no error anywhere. Re-reading immediately before
    the write narrows that window to the write itself; within this process, the one writer
    closes it, and between the running apps the turn each takes (:func:`_alone`): a sign-in
    removed in one is never written back by the other.
    """
    return _writer.submit(_write, change).result()


def queue_update(change: Change) -> None:
    """Queue *change* for the writer, after every one asked before it, and return at once:
    the GUI setters (operator, theme…), the board history at Run, the recent list once a project
    shows. Best-effort: a write that fails is logged. A read sees it at once
    (:func:`load_app_settings`). After another process wrote the file, a read applies again the
    changes still queued, some perhaps written meanwhile (:func:`_held`: a rare window, accepted):
    so *change* must leave the same file when applied twice (set a key, add what is missing),
    and no raising write (:func:`update_app_settings`) may change a key a queued change
    touches."""
    global _asked
    with _queued_lock:  # queued and submitted together: the writer takes them in this order
        _asked += 1
        _queued.append((_asked, change))
        _writer.submit(_write_queued, _asked, change)


def written() -> Future:
    """Done once every write asked before it has landed: a test waits for it before its settings
    folder goes (the app's exit joins the writer itself)."""
    return _writer.submit(lambda: None)


def _write(change: Change, number: int = 0) -> bool:
    """On the writer: the file re-read, *change* applied, the file written (raises); stamped
    with *number*, the queued change's (:data:`_STAMP`), when it is one.

    A raising write (*number* 0) writes back the stamp it read: the stamp must say which queued
    changes the file holds, and a raising write holds the same ones, since it never changes a key
    a queued change touches (:func:`queue_update`).

    A file that is there and cannot be read (a scanner holds it, another program left it half
    written) is read again after each pause of :data:`_READ_AGAIN`, the lock let go meanwhile;
    still unreadable, the change is refused (:class:`SettingsUnreadable`) and the file left as
    it is: the defaults written over it would lose the saved sign-ins, the recent projects and
    the operators."""
    for pause in _READ_AGAIN:
        try:
            return _write_now(change, number)
        except SettingsUnreadable:
            time.sleep(pause)
    return _write_now(change, number)


_said_unlocked = False  # :func:`_alone` said that this settings folder cannot lock


@contextmanager
def _alone(path: Path) -> Iterator[None]:
    """One process at a time re-reads, changes and replaces the settings file *path* (a lock on
    ``app_settings.json.lock`` beside it): on the writer only, and taken before
    :data:`_file_lock`, so no window ever waits for another program. One that keeps its turn
    (``log_share.LOCK_WAIT_S``) has the change refused: :class:`SettingsBusy`. A folder that
    cannot lock is written as it is, said in the log once."""
    global _said_unlocked
    lock = log_share.WriterLock(f"{path}.lock")
    try:
        with lock.turn() as mine:
            if not mine:
                raise SettingsBusy(BUSY)
            if lock.unlockable and not _said_unlocked:
                _said_unlocked = True
                logger.warning(
                    "%s cannot be locked: the settings are saved without taking turns with the "
                    "other Procedo programs",
                    lock.path,
                )
            yield
    finally:
        lock.close()


def _write_now(change: Change, number: int) -> bool:
    """One try of :func:`_write`: raises :class:`SettingsUnreadable`, nothing written, when the
    file cannot be read."""
    path = get_app_settings_file()
    # What the file holds, never a copy the watch is about to refresh.
    with _alone(path), _file_lock:
        try:
            on_disk = _parsed(path)
        except (OSError, ValueError) as e:
            raise SettingsUnreadable(UNREADABLE.format(path=path)) from e
        data = _filled(copy.deepcopy(on_disk))
        seen = copy.deepcopy(data)  # the copy the change was given, to find what it set
        if change(data) is False:
            return False
        if number:
            data[_STAMP] = [_PROCESS, number]
        save_app_settings(_merged(on_disk, seen, data))
    return True


def _merged(
    on_disk: dict[str, Any], seen: dict[str, Any], changed: dict[str, Any]
) -> dict[str, Any]:
    """The file to write: what it holds (*on_disk*, as the person wrote it), with the keys the
    change set or removed taken from *changed* (compared with *seen*, the copy it was given). A
    key the change set to a value of another type is written as its default, or left out when
    its owner gives the default (:func:`typed_keys`)."""
    out = dict(on_disk)
    set_now = {}
    for key in set(seen) | set(changed):
        if key not in changed:
            out.pop(key, None)
        elif key not in seen or changed[key] != seen[key]:
            set_now[key] = changed[key]
    typed = typed_keys(dict(set_now))
    for key in set_now:
        if key in typed:
            out[key] = typed[key]
        else:
            out.pop(key, None)
    return out


def _write_queued(number: int, change: Change) -> None:
    """On the writer: the queued change *number* written (logged when it cannot be: the Bench's
    footer then says "1 error: see the log"), then unqueued."""
    try:
        _write(change, number)
    except (SettingsUnreadable, SettingsBusy) as exc:  # its sentence says all: no traceback
        logger.error("A settings change was not saved: %s", exc)
    except Exception:  # noqa: BLE001 — best-effort: the writes after it still land
        logger.exception("Failed to save app settings")
    finally:
        with _queued_lock:
            _queued.pop(0)


def _set_key(key: str, value: Any) -> None:
    """One key of the settings file, queued (:func:`queue_update`)."""
    queue_update(lambda data: data.update({key: value}))


# ---------------------------------------------------------------------------
# Operator management
# ---------------------------------------------------------------------------


def add_operator(name: str) -> None:
    """Add a new operator to the list."""

    def mutate(data: dict[str, Any]) -> Any:
        if not name or name in data["operators"]:
            return False
        data["operators"].append(name)
        data["operators"].sort()

    queue_update(mutate)


def remove_operator(name: str) -> None:
    """Remove an operator from the list."""

    def mutate(data: dict[str, Any]) -> Any:
        if name not in data["operators"]:
            return False
        data["operators"].remove(name)
        if data["current"] == name:
            data["current"] = None

    queue_update(mutate)


def rename_operator(old_name: str, new_name: str) -> None:
    """Rename the operator *old_name* to *new_name*, the current one too when it was it."""

    def mutate(data: dict[str, Any]) -> Any:
        if old_name in data["operators"]:
            data["operators"].remove(old_name)
        if new_name not in data["operators"]:
            data["operators"].append(new_name)
            data["operators"].sort()
        if data["current"] == old_name:
            data["current"] = new_name

    queue_update(mutate)


def set_current_operator(name: str | None) -> None:
    """Set the current operator."""
    _set_key("current", name)


# ---------------------------------------------------------------------------
# Serial history & export folder
# ---------------------------------------------------------------------------


def add_board_to_history(board: str) -> None:
    """Add a board, by its key (:mod:`evidence_board`), to the history (keep last 20)."""

    def mutate(data: dict[str, Any]) -> Any:
        if not board or board in data["serial_history"]:
            return False
        data["serial_history"].insert(0, board)
        data["serial_history"] = data["serial_history"][:20]  # Keep last 20

    queue_update(mutate)


def add_recent_project(path: str) -> None:
    """Record a project path in the recent-projects list (keep last 10)."""

    def mutate(data: dict[str, Any]) -> Any:
        recent: list = data.get("recent_projects", [])
        # Move to front if already present, otherwise insert
        if path in recent:
            recent.remove(path)
        recent.insert(0, path)
        data["recent_projects"] = recent[:10]

    queue_update(mutate)


def forget_recent_project(path: str) -> None:
    """Take a project path out of the recent-projects list: a project moved away from it."""

    def mutate(data: dict[str, Any]) -> Any:
        recent: list = data.get("recent_projects", [])
        if path not in recent:
            return False
        recent.remove(path)
        data["recent_projects"] = recent

    queue_update(mutate)


def set_last_export_folder(folder: str) -> None:
    """Remember the last export folder used."""
    _set_key("last_export_folder", folder)


# ---------------------------------------------------------------------------
# Bundle Generator: remembered capability and skill subsets
# ---------------------------------------------------------------------------


def get_bundle_capability_subset() -> list[str] | None:
    """The capability ids last built into a bundle; None when none was remembered yet (the
    caller defaults to all), ``[]`` for an explicit "none"."""
    return strings("bundle_capability_subset")


def get_bundle_skill_subset() -> list[str] | None:
    """The authoring-skill ids last built into a bundle; None when none was remembered
    yet (the caller defaults to all), ``[]`` for an explicit "no skills"."""
    return strings("bundle_skill_subset")


def set_bundle_subsets(capability_ids: list[str], skill_ids: list[str]) -> None:
    """Remember the capability and authoring-skill ids chosen for a bundle, in one write."""
    subsets = {
        "bundle_capability_subset": list(capability_ids),
        "bundle_skill_subset": list(skill_ids),
    }
    queue_update(lambda data: data.update(subsets))


# ---------------------------------------------------------------------------
# Theme
# ---------------------------------------------------------------------------


def get_theme() -> str:
    """Return the configured application theme id."""
    return typed("theme", str, default("theme"))


def set_theme(theme_name: str) -> None:
    """Set the application theme id."""
    _set_key("theme", theme_name)


# ---------------------------------------------------------------------------
# Passive status indicators
# ---------------------------------------------------------------------------


def get_indicator_style() -> str:
    """Return the configured passive status indicator style id."""
    return typed("indicators", str, default("indicators"))


def set_indicator_style(style_name: str) -> None:
    """Set the passive status indicator style id."""
    _set_key("indicators", style_name)


def get_alert_sound() -> bool:
    """Whether the guided-manual auto-run plays an alert beep when it pauses
    for the operator (action needed) and on finish. Defaults to True."""
    return typed("alert_sound", bool, default("alert_sound"))


def set_alert_sound(enabled: bool) -> None:
    """Enable/disable the guided-manual auto-run alert beep."""
    _set_key("alert_sound", bool(enabled))


def get_break_on_fail() -> bool:
    """Whether the guided-manual auto-run stops on a failed check, as at a breakpoint (its
    "Break on fail" box). Defaults to True."""
    return typed("break_on_fail", bool, default("break_on_fail"))


def set_break_on_fail(enabled: bool) -> None:
    """Check/uncheck the guided-manual auto-run's "Break on fail" box on this PC."""
    _set_key("break_on_fail", bool(enabled))


#: The settings that remember a side pane folded: the interactive run's Values / Terminals /
#: Explorer pane, Studio's right panel (Assistant / Phases), the Export window's preview.
def get_side_pane_collapsed(key: str, *, default: bool | None = None) -> bool:
    """Whether the side pane *key* remembers (:data:`RUN_SIDE_PANE`, :data:`STUDIO_SIDE_PANE`)
    starts folded; *default*, else its :data:`KEYS` default, until the person folds or opens it
    once."""
    return typed(key, bool, KEYS[key].default if default is None else default)


def set_side_pane_collapsed(key: str, collapsed: bool) -> None:
    _set_key(key, bool(collapsed))


#: How many shared Python environments this computer keeps (``venv_pool``). Each
#: is a bundle's wheels and their dependencies — hundreds of megabytes — and one
#: is shared by every project on that bundle, so a handful covers a bench.


def get_max_venvs() -> int:
    """How many shared Python environments to keep on this computer.

    Never below one: zero would delete the environment of the project being
    opened the moment it was built, and every run after that would refuse.
    """
    return max(1, typed("max_venvs", int, default("max_venvs")))


def set_max_venvs(count: int) -> None:
    """Set the environment limit. Clamped to at least one, as the getter is."""
    _set_key("max_venvs", max(1, int(count)))


_MACHINE_ID_FILE = "machine_id"
_MACHINE_ID_LEN = 8
#: Beside the id: a fingerprint of the operating system's installation it was minted on.
_INSTALL_FILE = "machine_id.install"
#: An id minted while it could not be saved: kept for this process, never a new one per call.
_unsaved_id: str | None = None
_machine_id_lock = threading.Lock()  # one mint at a time: a second caller reads the first's id


def _install_fingerprint() -> str:
    """This operating-system installation, hashed (``""`` when it cannot be told): Windows'
    ``MachineGuid``, ``/etc/machine-id`` elsewhere. A copied profile or local data folder, or a
    sysprepped image, lands on another installation; a raw disk clone keeps it and is not told
    apart."""
    raw = ""
    try:
        if os.name == "nt":
            import winreg

            key = winreg.OpenKey(
                winreg.HKEY_LOCAL_MACHINE,
                r"SOFTWARE\Microsoft\Cryptography",
                0,
                winreg.KEY_READ | winreg.KEY_WOW64_64KEY,
            )
            with key:
                raw = str(winreg.QueryValueEx(key, "MachineGuid")[0])
        else:
            raw = Path("/etc/machine-id").read_text(encoding="ascii").strip()
    except (OSError, ValueError):
        return ""
    return hashlib.sha256(raw.encode()).hexdigest()[:16] if raw else ""


def _bind(folder: Path) -> None:
    """Record this installation beside a newly minted id."""
    here = _install_fingerprint()
    if not here:
        return
    try:
        atomic_write.write_text(folder / _INSTALL_FILE, here, encoding="ascii")
    except OSError:
        logger.warning("Could not record this installation in %s", folder, exc_info=True)


def _bound_elsewhere(folder: Path) -> bool:
    """Whether the id in *folder* was minted on another installation (this PC was cloned, or
    its local data copied from another); the fingerprint is recorded when it is missing."""
    here = _install_fingerprint()
    if not here:
        return False
    path = folder / _INSTALL_FILE
    try:
        bound = path.read_text(encoding="ascii").strip()
    except FileNotFoundError:
        bound = ""
    except (OSError, ValueError):
        return False
    if not bound:
        _bind(folder)  # an id from before the fingerprint: this installation adopts it
        return False
    return bound != here


def _read_machine_id(path: Path) -> str | None:
    """The id in *path*; ``None`` when there is no file or it holds no id. Any other
    ``OSError`` (a scanner holding the file) propagates: an id that exists is never
    taken for missing."""
    try:
        held = path.read_text(encoding="ascii").strip()
    except (FileNotFoundError, ValueError):
        return None
    return held if len(held) == _MACHINE_ID_LEN else None


def get_machine_id() -> str:
    """This PC's evidence-store identity: 8 hex digits generated once and kept in the
    LOCAL data folder (the hostname is a label only, never the key). Not in the settings
    file: that one is roaming, and two PCs sharing a profile would share one id — each
    would then judge the other's live ``.owner`` leases by its own process table.

    Minting is merge-safe and adopts a value another window wrote first, because this
    id is the writer identity in every ``.owner`` and the routing key of every outbox
    entry: two windows minting different ids for one machine would split them. A file
    that does not hold an id is replaced; one that cannot be read raises.

    **One id per PC, even cloned.** An id minted on another installation (a copied local data
    folder, a sysprepped image: :func:`_install_fingerprint`) is replaced by a new one: two PCs
    sharing an id would each take the other's live locks for its own dead ones
    (docs/plans/company_storage_design.md §8, F11). An id that cannot be saved is minted once
    for this process, never anew at each call.
    """
    global _unsaved_id
    with _machine_id_lock:
        path = app_identity.local_data_dir() / _MACHINE_ID_FILE
        held = _read_machine_id(path)
        if held and _bound_elsewhere(path.parent):
            minted = secrets.token_hex(_MACHINE_ID_LEN // 2)
            logger.warning(
                "This PC's machine id %s was made on another installation (a cloned PC or copied "
                "local data): it now has its own, %s",
                held,
                minted,
            )
            atomic_write.write_text(path, minted, encoding="ascii")
            _bind(path.parent)
            return minted
        if held:
            return held
        if _unsaved_id is not None:
            return _unsaved_id
        minted = secrets.token_hex(_MACHINE_ID_LEN // 2)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            atomic_write.create_bytes(path, minted.encode("ascii"))
            _bind(path.parent)
            return minted
        except FileExistsError:
            pass  # another window got there first, or the file is damaged
        except OSError:
            logger.warning("The machine id could not be saved in %s", path, exc_info=True)
            _unsaved_id = minted
            return minted
        held = _read_machine_id(path)
        if held:
            return held
        atomic_write.write_text(path, minted, encoding="ascii")  # damaged: replaced
        return minted


_STATION_NAME_FILE = "station_name"


def get_station_name() -> str:
    """The station name this PC writes in every result, "" when none was given. Kept in the
    LOCAL data folder beside the machine id, never in the roaming settings file: two PCs
    sharing a profile are two stations. A file that cannot be read reads as none."""
    try:
        path = app_identity.local_data_dir() / _STATION_NAME_FILE
        return path.read_text(encoding="utf-8").strip()
    except (OSError, ValueError):
        return ""


def set_station_name(name: str) -> None:
    """Set this PC's station name; "" removes it (the computer's name again)."""
    path = app_identity.local_data_dir() / _STATION_NAME_FILE
    if not name.strip():
        path.unlink(missing_ok=True)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write.write_text(path, name.strip(), encoding="utf-8")


def station_id(name: str | None = None) -> str:
    """The station a result records (OpenHTF's ``station_id``): this PC's station name (*name*
    when it was read already), else the computer's name."""
    return (get_station_name() if name is None else name) or socket.gethostname()


def get_default_evidence_root() -> str:
    """Machine-wide PARENT for evidence folders (empty = none).

    A project's evidence folder is the path its own entry names, exactly as typed
    (2026-09-19) -- the store adds no level of its own -- so this is what the
    Evidence tab pre-fills a NEW folder under (``<default>/<project name>``,
    editable), never the folder itself: one folder shared by every project on the
    bench would interleave their boards.
    """
    return typed("default_evidence_root", str, default("default_evidence_root"))


def set_default_evidence_root(path: str) -> None:
    _set_key("default_evidence_root", path.strip())


# ---------------------------------------------------------------------------
# Image generator settings
# ---------------------------------------------------------------------------


def _image_generator_defaults() -> dict[str, Any]:
    """Return the default image-generator settings dict."""
    return {
        "img_size": 1024,
        "render_size": 4096,
        "window_mm_zoomed": 40.0,
        "window_mm_wide": 200.0,
        "cross_arm_mm_zoomed": 3.0,
        "cross_thickness_px_zoomed": 6,
        "cross_arm_mm_wide": 6.0,
        "cross_thickness_px_wide": 12,
        "parallel_render": False,
        "parallel_export": True,
        "max_workers": 0,
        "batch_size": 50,
    }


def get_image_generator_settings(cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    """Image-generator settings: the built-in defaults overlaid with the ``image_generator``
    override of a project's ``config.json`` as read (*cfg*; None: the defaults alone).
    Per-project only — there is no app-wide layer."""
    override = (cfg or {}).get("image_generator")
    return _image_generator_defaults() | (override if isinstance(override, dict) else {})


# ---------------------------------------------------------------------------
# Search dialog: remembered filters
# ---------------------------------------------------------------------------


def get_last_search_filters() -> tuple[str, str, str]:
    """The search dialog's last part number, board and test filters, remembered per machine
    (verdict and the date range describe a moment, not a habit, so they are not)."""
    data = load_app_settings()
    part_number, board, test = (
        typed(f"search_last_{name}", str, "", data) for name in ("part_number", "board", "test")
    )
    return part_number, board, test


def set_last_search_filters(part_number: str, board: str, test: str) -> None:
    """Persist the search dialog's part number, board and test filters."""

    def mutate(data: dict[str, Any]) -> Any:
        data["search_last_part_number"] = part_number
        data["search_last_board"] = board
        data["search_last_test"] = test

    queue_update(mutate)
