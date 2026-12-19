"""Display-snapshot store (task #29) — Qt-free.

The main-app DISPLAY data (extract_meta / extract_steps /
extract_expected / extract_equipment_requirements) must come from the
PROJECT bundle's PINNED wheel, not the app process's own
``rules_packager_base``. This store holds the result of ONE sweep, the
``display_snapshot`` op of the project's TOOLS engine (the persistent
process in the PROJECT venv, ``procedo.engine_client.engine``), and serves it to
:mod:`pack_extractors`, which asks the same engine for one document
(``extract``) whenever no fresh snapshot entry exists.

Freshness model (checked on EVERY read, so a stale value is never
served):
  * per test  — the entry's ``mtime_ns`` (procedure.json at extraction
    time) must equal the file's CURRENT ``st_mtime_ns``;
  * per project — the bundle key (mtimes of ``<project>/bundle`` and
    this machine's install record for the project) captured before the
    sweep must still match; a bundle reinstall drops the whole snapshot.

Why no snapshot of the wheel in this process: the engine is keyed by
the bundle, so a reinstall starts a fresh one and never serves a stale
loaded wheel. Every sweep reads the tests afresh. Measured on the
reference project: see docs/plans/engine_process.md.

Thread-safety: one module lock guards the published-snapshot dict
(swap-on-publish); one lock per project serializes concurrent sweeps.
:func:`build` runs off the GUI thread (``project_load.sweep``: the project
open, then the folder watcher's re-sweeps).
"""

from __future__ import annotations

import functools
import logging
import os
import threading
from collections.abc import Iterable
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

from . import project_local_state
from .project_local_state import existing_venv_python, install_record

if TYPE_CHECKING:
    from .file_cache import FileCache

logger = logging.getLogger(__name__)

#: Sentinel returned by :func:`domain_value` when the snapshot cannot
#: serve the request (no snapshot / stale / error-marked key). Distinct
#: from every legitimate extractor value, including ``None`` and ``[]``.
MISS = object()
#: What an engine ask says, never made, when the project has no environment on this PC.
NO_ENVIRONMENT = "the project has no environment on this PC yet"

_TIMEOUT_DEFAULT = 30  # seconds, the TOOLS engine's deadline; a warm sweep takes milliseconds
_ENV_TIMEOUT = "PROCEDO_DISPLAY_SNAPSHOT_TIMEOUT"

_DISPLAY_KEYS = ("meta", "steps", "expected", "equipment")


class _ProjectSnapshot:
    """One project's published sweep result."""

    __slots__ = ("bundle_key", "entries", "wheel", "sweep_seconds")

    def __init__(
        self, bundle_key: tuple, entries: dict[str, dict], wheel: dict, sweep_seconds: float
    ) -> None:
        self.bundle_key = bundle_key
        self.entries = entries  # folder -> raw runner entry dict
        self.wheel = wheel  # {"module", "file", "version"}
        self.sweep_seconds = sweep_seconds


_lock = threading.Lock()
_snapshots: dict[str, _ProjectSnapshot] = {}  # norm root -> snapshot
_build_locks: dict[str, threading.Lock] = {}  # norm root -> sweep lock
#: norm root -> (project_local_state.resolution_generation(), bundle key): the key the reads
#: compare with, so serving a row costs no stat (each one a round trip on a share).
_keys: dict[str, tuple[int, tuple]] = {}
#: norm root -> the resolution_generation() a sweep found the project without an environment
#: under: until something says that may have changed (a build), the engine is not asked —
#: every ask would fail (a first open on this PC asked twice per test).
_without_environment: dict[str, int] = {}


# --------------------------------------------------------------------------- #
# Key helpers                                                                 #
# --------------------------------------------------------------------------- #


def _norm(path: Path | str) -> str:
    """Case/format-normalized project key (Windows paths are
    case-insensitive; consumers hand us the root in varying shapes).
    Resolved once per spelling: every read asks, once per test row."""
    return _resolved(os.path.abspath(path))


@functools.lru_cache(maxsize=256)
def _resolved(absolute: str) -> str:
    # ``realpath``, not ``Path.resolve()``: the same path, without the stat of the folder that
    # resolve adds to catch a symlink loop (the project's open has just looked at it).
    return os.path.normcase(os.path.realpath(absolute))


def bundle_key(project_root: Path, record: bool = True, files: FileCache | None = None) -> tuple:
    """FULL-invalidation key: bundle dir + install record mtimes.
    ``import_bundle_to_project`` swaps ``<project>/bundle`` into place
    (dir mtime changes) and the installer rewrites the install record —
    either moves the key. The record is MACHINE-LOCAL, beside the venv
    whose contents this snapshot came out of, so it is asked for rather
    than composed: composed from the project it would name a file that
    nothing writes any more, and the key would stop moving on reinstall. Without *record*: the
    bundle's own three, stats only (finding the record resolves the environment key, which
    reads the bundle's files): Studio's bundle watch, the record having a watch of its own.
    *files*: the action's reading of the bundle (the record is found through it)."""
    bundle = project_root / "bundle"
    key = []
    for p in (
        bundle,
        bundle / "bundle.json",
        bundle / "defaults.json",
        *((install_record(project_root, files),) if record else ()),
    ):
        try:
            key.append(p.stat().st_mtime_ns if p is not None else None)
        except OSError:
            key.append(None)
    return tuple(key)


def saw_defaults(key: tuple) -> bool:
    """Whether the :func:`bundle_key` *key* found the bundle's ``defaults.json``."""
    return key[2] is not None


def read_bundle_key(project_root: Path, files: FileCache | None = None) -> tuple:
    """:func:`bundle_key` read now, and remembered for the reads (:func:`kept_bundle_key`).
    *files*: as :func:`bundle_key`."""
    generation = (
        project_local_state.resolution_generation()
    )  # before the read: a forget during it wins
    key, norm = bundle_key(project_root, files=files), _norm(project_root)
    with _lock:
        _keys[norm] = (generation, key)
    return key


def kept_bundle_key(project_root: Path | str) -> tuple:
    """The bundle key as last read for this project, read again only when something said the
    bundle may have changed: ``project_local_state.forget_resolved`` (every bundle swap, install
    and pull calls it, and F5), :func:`invalidate_all` / :func:`invalidate_project`, a sweep, and
    the folder watcher's bundle check (:func:`bundle_key_current`), which read it fresh. What the
    reads compare with, and what the project's engine is kept under (``engine``)."""
    norm = _norm(project_root)
    with _lock:
        kept = _keys.get(norm)
    if kept is not None and kept[0] == project_local_state.resolution_generation():
        return kept[1]
    return read_bundle_key(project_root)


def timeout() -> int:
    """The deadline of every TOOLS op the app asks (seconds; ``PROCEDO_DISPLAY_SNAPSHOT_TIMEOUT``)."""
    try:
        return int(os.environ.get(_ENV_TIMEOUT, _TIMEOUT_DEFAULT))
    except (TypeError, ValueError):
        return _TIMEOUT_DEFAULT


def tools_answer(
    project_root: Path | str,
    spec: dict[str, Any],
    level: int = logging.WARNING,
    deadline: float | None = None,
    fresh: bool = False,
) -> dict[str, Any]:
    """``spec`` (an ``_engine_ops`` op) answered by the project's TOOLS engine, never raising: the
    op's result, or ``{"ok": False, "error"}`` when it cannot answer (no editor, no venv, a dead
    engine). A failure is logged here, the one place, at ``level`` with the op and the project
    (DEBUG when the app is closing or nobody waits for the answer any more: not a fault).
    ``deadline``: seconds, :func:`timeout` when None. *fresh*: the op writes files or results —
    the bundle and the venv are looked at again first (``engine.tools_op``)."""
    if not fresh and environment_missing(project_root):
        logger.debug("engine op %s not asked for %s: no environment", spec.get("op"), project_root)
        return {"ok": False, "error": NO_ENVIRONMENT}
    quiet = False  # not a fault: the app is closing, or the request was no longer asked
    try:
        # Optional editor integration, lazy (the engine imports this module).
        from procedo.engine_client import engine

        out = engine.tools_op(
            Path(project_root), spec, timeout() if deadline is None else deadline, fresh=fresh
        )
        quiet = engine.unasked(out)
    except Exception as exc:  # noqa: BLE001 — no editor, venv or transport: said in the answer
        out = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    if not out.get("ok"):
        logger.log(
            logging.DEBUG if quiet else level,
            "engine op %s not answered for %s: %s",
            spec.get("op"),
            project_root,
            out.get("error"),
        )
    return out


def look_for_environment(project_root: Path | str, files: FileCache | None = None) -> bool:
    """Whether this PC has the project's environment, looked at now; when it has none, the
    project is marked so (:func:`environment_missing`) until something says that may have
    changed (``project_local_state.forget_resolved``: a build, an install). *files*: as
    ``venv_key.read_bundle_manifest``."""
    key = _norm(project_root)
    generation = project_local_state.resolution_generation()  # before the look: a build wins
    if existing_venv_python(Path(project_root), files) is None:
        logger.debug("no machine-local venv for %s", project_root)
        with _lock:
            _without_environment[key] = generation
        return False
    with _lock:
        _without_environment.pop(key, None)  # one look that found none is not the session's
    return True


def environment_missing(project_root: Path | str) -> bool:
    """The last look (:func:`look_for_environment`) found no environment for the project and
    nothing has said since that it may have changed: an engine ask would only fail (each one
    resolving the venv again, round trips on a share)."""
    with _lock:
        without = _without_environment.get(_norm(project_root))
    return without == project_local_state.resolution_generation()


def _build_lock_for(key: str) -> threading.Lock:
    with _lock:
        lock = _build_locks.get(key)
        if lock is None:
            lock = _build_locks[key] = threading.Lock()
        return lock


# --------------------------------------------------------------------------- #
# Sweep                                                                       #
# --------------------------------------------------------------------------- #


def build(
    project_root: Path | str, tests: Iterable[str] | None = None, files: FileCache | None = None
) -> bool:
    """Run one sweep in the PROJECT venv and publish the result.

    ``tests=None`` = full sweep (replaces the project's snapshot);
    ``tests=[folder, ...]`` = re-extract only those tests (merged into
    the existing snapshot when the bundle key still matches, else the
    partial result becomes the new snapshot). Returns True when a
    snapshot was published. Never raises — any failure logs and returns
    False, leaving pack_extractors asking the engine per document.
    *files*: the action's reading (:func:`look_for_environment`).
    """
    root = Path(project_root)
    key = _norm(root)
    if not look_for_environment(root, files):
        return False
    requested = list(tests) if tests is not None else None
    spec = {"op": "display_snapshot", "project": str(root), "tests": requested}
    # Capture the bundle key BEFORE the sweep: if the bundle is swapped
    # mid-sweep, the published key is already stale and every read
    # drops the snapshot — fails safe: nothing is served from it.
    snap_key = read_bundle_key(root)

    with _build_lock_for(key):
        import time

        started = time.monotonic()
        result = tools_answer(root, spec)
        if not result.get("ok"):  # nothing is published
            return False
        elapsed = time.monotonic() - started

        new_entries: dict[str, dict] = {}
        for entry in result.get("tests") or []:
            if isinstance(entry, dict) and isinstance(entry.get("folder"), str):
                new_entries[entry["folder"]] = entry
        wheel = result.get("wheel") if isinstance(result.get("wheel"), dict) else {}

        with _lock:
            prior = _snapshots.get(key)
            if requested is not None and prior is not None and prior.bundle_key == snap_key:
                # Partial refresh: merge; requested-but-absent folders
                # (deleted tests) drop out of the snapshot.
                entries = dict(prior.entries)
                for folder in requested:
                    entries.pop(folder, None)
                entries.update(new_entries)
                wheel = wheel or prior.wheel
                elapsed = prior.sweep_seconds
            else:
                entries = new_entries
            _snapshots[key] = _ProjectSnapshot(
                snap_key,
                entries,
                wheel,
                elapsed,
            )
        logger.debug(
            "display snapshot published for %s: %d tests in %.3fs (wheel %s)",
            root,
            len(new_entries),
            elapsed,
            wheel,
        )
        return True


# --------------------------------------------------------------------------- #
# Reads                                                                       #
# --------------------------------------------------------------------------- #


def fresh_entry(
    project_root: Path | str, procedure_path: Path, seen: dict | None = None
) -> dict | None:
    """The raw snapshot entry for ``procedure_path``, or None when the
    snapshot can't serve it (missing / test edited since the sweep /
    bundle changed since the sweep). *seen*: the entry the file was found fresh for already
    (one document's lookups: its meta, its instruments…): while the snapshot holds that very
    entry, the file is not looked at again."""
    key = _norm(project_root)
    with _lock:
        snap = _snapshots.get(key)
    if snap is None:
        return None
    if kept_bundle_key(project_root) != snap.bundle_key:
        # Bundle changed under us: the whole snapshot is wrong-wheel.
        with _lock:
            if _snapshots.get(key) is snap:
                del _snapshots[key]
        return None
    entry = snap.entries.get(Path(procedure_path).parent.name)
    if entry is None:
        return None
    if entry is seen:
        return entry
    try:
        _st = Path(procedure_path).stat()
        current = _st.st_mtime_ns
    except OSError:
        return None
    if current != entry.get("mtime_ns") or (
        entry.get("size") is not None and _st.st_size != entry.get("size")
    ):
        return None
    return entry


def domain_value(project_root: Path | str, procedure_path: Path, key: str) -> Any:
    """Rehydrated snapshot value for one display domain, or :data:`MISS`.

    ``meta`` -> SimpleNamespace (all wheel fields + ``display_name``);
    ``steps`` / ``expected`` / ``equipment`` -> list of SimpleNamespace
    with ``media`` / ``channels`` as tuples — duck-type-identical to
    the wheel dataclasses, so downstream attribute access is unchanged.
    Error-marked keys (see the runner) miss, sending that ONE domain to
    the engine's ``extract``.
    """
    return entry_value(fresh_entry(project_root, procedure_path), key)


def entry_value(entry: dict | None, key: str) -> Any:
    """:func:`domain_value` of a :func:`fresh_entry` *entry* (None: :data:`MISS`)."""
    data = entry.get("data") if entry is not None else None
    if not isinstance(data, dict) or key not in data:
        return MISS
    return rehydrated(key, data[key])


def rehydrated(key: str, raw: Any) -> Any:
    """One domain's JSON payload as the engine sends it (a sweep entry's, an
    ``extract`` op's): ``meta`` -> SimpleNamespace, every other key -> list of
    SimpleNamespace; :data:`MISS` when the payload has the wrong shape."""
    if key == "meta":
        return _rehydrate(raw) if isinstance(raw, dict) else MISS
    if not isinstance(raw, list):
        return MISS
    return [_rehydrate(item) for item in raw]


def text_newer(project_root: Path | str, procedure_path: Path) -> bool:
    """Sweep-computed "canonical text newer than json" flag for the
    stale badge. False when the snapshot can't serve the test."""
    entry = fresh_entry(project_root, procedure_path)
    return bool(entry and entry.get("text_newer"))


def has_snapshot(project_root: Path | str) -> bool:
    """True when a snapshot is published for the project (freshness of
    individual entries is still checked per read)."""
    with _lock:
        return _norm(project_root) in _snapshots


def bundle_key_current(project_root: Path | str) -> bool:
    """True iff a snapshot exists AND its bundle key still matches the
    on-disk bundle. The watcher uses this to turn config-dir churn into
    a full re-sweep ONLY when the bundle actually changed. The key is read
    afresh either way: what is kept of it (the engine's) follows the change."""
    root = Path(project_root)
    key = read_bundle_key(root)
    with _lock:
        snap = _snapshots.get(_norm(root))
    return snap is not None and snap.bundle_key == key


def needs_refresh(project_root: Path | str, folder: str) -> bool:
    """True when tests/<folder> should be re-swept: no snapshot entry,
    procedure.json mtime moved, or the text_newer flag flipped (the
    stale badge must track procedure_text.md saves too)."""
    root = Path(project_root)
    with _lock:
        snap = _snapshots.get(_norm(root))
    if snap is None:
        return True
    entry = snap.entries.get(folder)
    proc_path = root / "tests" / folder / "procedure.json"
    if entry is None:
        return proc_path.exists()
    try:
        _st = proc_path.stat()
        current = _st.st_mtime_ns
    except OSError:
        return True  # entry exists but file vanished -> re-sweep drops it
    if current != entry.get("mtime_ns") or (
        entry.get("size") is not None and _st.st_size != entry.get("size")
    ):
        return True
    text_path = proc_path.parent / "procedure_text.md"
    try:
        now_newer = text_path.stat().st_mtime > proc_path.stat().st_mtime
    except OSError:
        now_newer = False
    return now_newer != bool(entry.get("text_newer"))


def snapshot_folders(project_root: Path | str) -> list[str]:
    """Folders currently present in the published snapshot (empty when
    none). Used by the watcher to include DELETED tests in a partial
    re-sweep so their entries get dropped."""
    with _lock:
        snap = _snapshots.get(_norm(project_root))
    return sorted(snap.entries) if snap is not None else []


def sweep_info(project_root: Path | str) -> dict | None:
    """Debug/verify surface: ``{"wheel": {...}, "tests": int,
    "sweep_seconds": float}`` for the published snapshot, or None."""
    with _lock:
        snap = _snapshots.get(_norm(project_root))
    if snap is None:
        return None
    return {
        "wheel": dict(snap.wheel),
        "tests": len(snap.entries),
        "sweep_seconds": snap.sweep_seconds,
    }


# --------------------------------------------------------------------------- #
# Invalidation                                                                #
# --------------------------------------------------------------------------- #


def invalidate_all() -> None:
    """Drop every published snapshot. Wired into
    ``pack_extractors.invalidate_caches`` (which
    ``bundle_registry.invalidate_caches`` already fans out to on every
    library/bundle mutation) — one seam, no new call sites."""
    with _lock:
        _snapshots.clear()
        _keys.clear()


def invalidate_project(project_root: Path | str) -> None:
    """Drop one project's snapshot (e.g. before a forced re-sweep)."""
    with _lock:
        _snapshots.pop(_norm(project_root), None)
        _keys.pop(_norm(project_root), None)


def invalidate_test(project_root: Path | str, folder: str) -> None:
    """Drop one test's entry so reads fall back until the next sweep."""
    key = _norm(project_root)
    with _lock:
        snap = _snapshots.get(key)
        if snap is not None and folder in snap.entries:
            entries = dict(snap.entries)
            entries.pop(folder, None)
            _snapshots[key] = _ProjectSnapshot(
                snap.bundle_key,
                entries,
                snap.wheel,
                snap.sweep_seconds,
            )


# --------------------------------------------------------------------------- #
# Rehydration                                                                 #
# --------------------------------------------------------------------------- #


def _rehydrate(value: Any) -> Any:
    """JSON value -> attribute duck-type: dicts become SimpleNamespace,
    lists become tuples (media/channels are tuples on the dataclasses),
    scalars pass through."""
    if isinstance(value, dict):
        return SimpleNamespace(**{k: _rehydrate(v) for k, v in value.items()})
    if isinstance(value, list):
        return tuple(_rehydrate(v) for v in value)
    return value
