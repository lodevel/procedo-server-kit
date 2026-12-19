"""Whether a project's bundle still matches its signature, and how it differs from the bundle as
built.

A user may edit the files of a project's bundle by hand (his responsibility): the sync carries
them as any other (``project_sync_bundle``), and the app says so. The **signature** is the
digest the bundle's ``bundle.json`` names (``bundle_registry.Bundle.verify_integrity``) over the
files that travel with the project (``project_bundle.travels``): ``__pycache__`` and the like
never count. ``bundle.json`` counts too, every value of it but that signature
(``library_entry.signed_manifest``): its layout does not. It hashes every file, wheels
included, so it is slow: :func:`matches` keeps each
project's answer for as long as its bundle's stamps (size, mtime of each file) do not move — the
sync's check (``project_sync_bundle.intact``), Bench's footer and Project Configuration share it.
None of it may run on a GUI thread.

**Which files differ** is only knowable against the original: the same id and version in THIS
PC's Bundle Library (``bundle_registry.find_bundle``), file by file over the files that travel —
changed, added (here only) or removed (in the original only); ``bundle.json`` is changed when
one of its values but the signature is. Without it in the library, nothing
is listed (:attr:`Signature.differences` is None).

Qt-free, stdlib only.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import bundle_registry, library_entry, project_bundle, workers
from .project_origin import Stamp

log = logging.getLogger(__name__)

CHANGED = "changed"
ADDED = "added"
REMOVED = "removed"
#: The folder of a bundle that holds its wheels: what the project's Python environment is
#: built from.
WHEELS = "wheels/"
#: How many differing files a line of text names before "…and N more".
LISTED = 5
#: How long a run's end waits for its bundle's answer (:meth:`Asked.wait`), in seconds: past it,
#: the run records no answer (a share that stalls never holds the run's end back).
ANSWER_WAIT_S = 30.0

#: Project folder (its key) -> (the bundle's stamps, matches or not, its files' digests: what
#: :func:`differences` takes instead of hashing them again).
_SEEN: dict[str, tuple[str, bool, dict[str, tuple[str, int]]]] = {}
_SEEN_GUARD = threading.Lock()


@dataclass(frozen=True)
class Signature:
    """A project's bundle checked against its signature."""

    id: str
    version: str
    modified: bool
    #: Modified: each differing file (its POSIX path in ``bundle/``, :data:`CHANGED` /
    #: :data:`ADDED` / :data:`REMOVED`), by path; None when this PC's library lacks the original
    #: (nothing can be listed). ``()`` when the bundle matches its signature.
    differences: tuple[tuple[str, str], ...] | None = ()

    @property
    def wheels_differ(self) -> bool:
        """Whether a differing file is a wheel: the project's environment is built from them."""
        return any(path.startswith(WHEELS) for path, _kind in self.differences or ())


def stamps(project_path: Path) -> dict[str, Stamp]:
    """The bundle's files that travel, by their path in the project (``bundle/…``), each its
    size and mtime as a sync's scan stamps it; ``{}`` without a bundle."""
    root = project_bundle.project_bundle_path(Path(project_path))
    if not root.is_dir():
        return {}
    found = {}
    for rel, path in project_bundle.travelling(root):
        info = path.stat()
        found[f"bundle/{rel}"] = Stamp(info.st_size, info.st_mtime)
    return found


def _key(project_path: Path) -> str:
    return os.path.normcase(os.path.realpath(project_path))


def matches(
    project_path: Path,
    seen: Mapping[str, Stamp] | None = None,
    *,
    bundle: Any = project_bundle.UNREAD,
) -> bool:
    """Whether the project's bundle is whole and as built: its ``bundle.json`` and
    ``defaults.json`` load, and the digest of the files that travel with it is the one its
    manifest names. *seen*: its files' stamps when the caller scanned them already (a sync's
    scan of the project: its ``bundle/…`` entries), else they are read now (:func:`stamps`).
    *bundle*: as the caller read it (None: none), else read when it must be hashed.
    The answer is kept for as long as those stamps do not move."""
    current = stamps(project_path) if seen is None else seen
    digest = hashlib.sha256(
        json.dumps(sorted((rel, s.size, s.mtime) for rel, s in current.items())).encode()
    ).hexdigest()
    key = _key(project_path)
    with _SEEN_GUARD:
        known = _SEEN.get(key)
    if known is not None and known[0] == digest:
        return known[1]
    if _is_read(bundle) and not _still_there(bundle, current):
        bundle = project_bundle.UNREAD  # replaced since: its verdict would be kept wrongly
    if bundle is project_bundle.UNREAD:
        bundle = project_bundle.read_active_bundle(Path(project_path)) if current else None
    whole, files = False, {}  # its files' digests kept for differences
    if current and bundle is not None and bundle.bundle_sha256:
        files = _files_of(bundle)
        whole = bundle.signs(files)
    if bundle is None and current:  # its files are there and did not load: asked again
        return False
    with _SEEN_GUARD:
        _SEEN[key] = (digest, whole, files)
    return whole


def _is_read(bundle: Any) -> bool:
    """Whether *bundle* is a caller's read of a bundle (neither none nor ``UNREAD``)."""
    return bundle is not None and bundle is not project_bundle.UNREAD


def _still_there(bundle: bundle_registry.Bundle, current: Mapping[str, Stamp]) -> bool:
    """Whether the files *bundle*'s load read are still those *current* stamps."""
    for name, (size, mtime) in bundle.read_stamps.items():
        stamp = current.get(f"bundle/{name}")
        if stamp is None or (stamp.size, stamp.mtime) != (size, mtime):
            return False
    return True


def _files(
    root: Path, manifest: Any = None, loaded: Mapping[str, bytes] | None = None
) -> dict[str, tuple[str, int]]:
    """Each file of the bundle folder *root* its signature counts (what travels), its sha256
    and size (``library_entry.file_digests``)."""
    return library_entry.file_digests(
        root, library_entry.BUNDLE, keep=project_bundle.travels, manifest=manifest, loaded=loaded
    )


def _files_of(bundle: bundle_registry.Bundle) -> dict[str, tuple[str, int]]:
    """:func:`_files` of a loaded bundle, from what its load read (its ``bundle.json`` and
    ``defaults.json``), never read again."""
    return _files(bundle.root, bundle.manifest, bundle.loaded_files())


def modified(project_path: Path, bundle: Any = project_bundle.UNREAD) -> bool:
    """Whether the project has a bundle that does not match its signature (:func:`matches`);
    False without a bundle, which is said otherwise (``project_bundle.BUNDLE_MISSING``).
    *bundle*: as the caller read it (a run's start; None: none), else read when it must be
    hashed."""
    current = stamps(project_path)
    return bool(current) and not matches(project_path, current, bundle=bundle)


def differences(
    here: Path,
    original: Path,
    mine: Mapping[str, tuple[str, int]] | None = None,
    theirs: Mapping[str, tuple[str, int]] | None = None,
) -> tuple[tuple[str, str], ...]:
    """How the bundle folder *here* differs from the bundle folder *original*, file by file over
    what its signature counts, by path: :data:`CHANGED`, :data:`ADDED`, :data:`REMOVED`.
    ``bundle.json`` is :data:`CHANGED` when a value of it but the signature differs; () when
    only the signature does (:func:`same_files`). *mine*, *theirs*: the digests of *here*'s and
    of *original*'s files when the caller holds them (:func:`check`), else they are read."""
    mine = _files(here) if mine is None else mine
    theirs = _files(original) if theirs is None else theirs
    found = [(path, CHANGED) for path in mine if path in theirs and mine[path] != theirs[path]]
    found += [(path, ADDED) for path in mine if path not in theirs]
    found += [(path, REMOVED) for path in theirs if path not in mine]
    return tuple(sorted(found))


def check(
    project_path: Path,
    library_path: Path | None = None,
    bundle: Any = project_bundle.UNREAD,
    original: bundle_registry.Bundle | None = None,
) -> Signature | None:
    """The project's bundle against its signature and, when it does not match, against the
    same id and version in this PC's Bundle Library (*library_path*: that library); None
    without a bundle that loads. *bundle*: the project's bundle when the caller read it for
    the same action (the footer's stamp; None: none), else it is read now (and when it was
    replaced since); *original*: the library's, when the caller holds it (the one just
    imported from it), else found now. Hashes files: never on a GUI thread."""
    current = stamps(project_path)
    if _is_read(bundle) and not _still_there(bundle, current):
        bundle = project_bundle.UNREAD  # the one there now is named and compared
    if bundle is project_bundle.UNREAD:
        bundle = project_bundle.read_active_bundle(Path(project_path))
    if bundle is None:
        return None
    if matches(project_path, current, bundle=bundle):
        return Signature(bundle.id, bundle.version, False)
    if original is None:
        original = bundle_registry.find_bundle(bundle.id, bundle.version, library_path)
    with _SEEN_GUARD:
        known = _SEEN.get(_key(project_path))  # what matches just hashed
    mine = known[2] if known is not None else {}
    if not mine:  # none hashed (no signature)
        mine = _files_of(bundle)
    found = None
    if original is not None:
        found = differences(bundle.root, original.root, mine, _files_of(original))
    return Signature(bundle.id, bundle.version, True, found)


def same_files(bundle_id: str, version: str) -> str:
    """What is said of a modified bundle whose every file is the original's, every value of its
    ``bundle.json`` included: only the signature it declares was changed."""
    return f"Every file matches {bundle_id} {version} as built: only the signature in its bundle.json differs."


def lines(found: tuple[tuple[str, str], ...], shape: Callable[[str, str], str]) -> list[str]:
    """The first :data:`LISTED` differing files, each as *shape* (path, kind) writes it, then
    ``…and N more`` for the rest."""
    shown = [shape(path, kind) for path, kind in found[:LISTED]]
    if len(found) > LISTED:
        shown.append(f"…and {len(found) - LISTED} more")
    return shown


class Asked:
    """:func:`modified` asked on one of the app's workers: a run asks it at its start, while its test
    runs, and records the answer when it is saved (``run_provenance.signed``). The answer the
    project's open or its last sync left (:func:`matches`) comes at once; a bundle whose stamps
    moved since is hashed here, never on the GUI thread."""

    def __init__(self, project_path: Path, bundle: Any = project_bundle.UNREAD) -> None:
        self._answer: bool | None = None
        project_path = Path(project_path)
        self._job = workers.submit(lambda: self._ask(project_path, bundle), name="bundle-signature")

    def _ask(self, project_path: Path, bundle: Any) -> None:
        try:
            self._answer = modified(project_path, bundle)
        except Exception:  # noqa: BLE001 — a run is never lost for it: it records no answer
            log.warning("The bundle of %s was not checked", project_path, exc_info=True)

    def wait(self) -> None:
        """Until the answer is in, or :data:`ANSWER_WAIT_S` has passed (for a worker, before it
        hands the run back): then :meth:`answer` says None, the run records no answer."""
        self._job.join(ANSWER_WAIT_S)

    def then(self, send: Callable[[Any], None]) -> Callable[[Any], None]:
        """*send*, called once the answer is in (or :meth:`wait` gave up): the worker that runs a
        test hands it back through it, so its save reads the answer without ever waiting on the
        GUI thread."""

        def after(value: Any) -> None:
            self.wait()
            send(value)

        return after

    def answer(self) -> bool | None:
        """Whether the bundle was modified; None while it is not known."""
        return None if self._job.is_alive() else self._answer
