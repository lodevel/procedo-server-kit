"""What this PC keeps of a run's pictures, in the per-PC cache every server store keeps its runs in
(:mod:`evidence_remote_cache`: the same folder, the same layout, the same ceiling; owner
2026-11-25: one cache, the same behaviour on every storage):

* a folder store's run on a share keeps its pictures there (:func:`copied`), read ahead in the
  background (:mod:`run_read_ahead`) or when a report or a run's page needs them: one file per
  picture, the one the store holds (stored compressed already, :mod:`run_png`), embedded in a
  report as it is.

A run never changes once saved and its entry is addressed by its run id — a folder named after
another run is never taken for it (:func:`entry`) — so what is found there is the run's own. A
server store's run folder already IS its entry (fetched whole); the outbox is this disk and keeps
nothing here. Qt-free; every read and write here runs on a worker.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path

from . import atomic_write, outbox_reads, run_record
from .evidence_missing import NOT_FOUND, UNREACHABLE, missing_text
from .evidence_remote_cache import (
    PICTURES_MARK,
    default_cache_dir,
    hold,
    release,
    run_entry,
    used,
    written,
)
from .evidence_store import CURRENT_RUN, EvidenceError, EvidenceKey, EvidenceStore, OpContext
from .evidence_tree import safe_relative
from .report_evidence import file_url, is_picture, loading_src

log = logging.getLogger(__name__)


def entry(store: EvidenceStore | None, key: EvidenceKey | None, run_dir: Path) -> Path | None:
    """This PC's cache entry of the run *key* names, whose folder is *run_dir*: None for a run
    still waiting in this PC's outbox, for a key that names no run of its own, and for a folder
    that is not that run's (a run's folder is named by its run id: another run's folder is never
    taken for it)."""
    if store is None or key is None or not key.test_id or key.run_id in (None, CURRENT_RUN):
        return None
    if Path(run_dir).name != key.run_id:
        return None
    outbox = getattr(store, "outbox", None)
    if outbox is not None and Path(run_dir).is_relative_to(outbox):
        return None
    return run_entry(
        default_cache_dir(), store.io.identity, key.project_id, key.board, key.test_id, key.run_id
    )


def copied(store: EvidenceStore | None) -> bool:
    """Whether the store's runs' pictures are copied to this PC: a folder store on a share (a
    remote root keeping no cache of its own)."""
    return (
        store is not None
        and getattr(store, "cache_dir", None) is None
        and store.latency_class() == "remote"
    )


def refetched(store: EvidenceStore | None, key: EvidenceKey | None, run_dir: Path) -> Path:
    """The run's folder on this PC: a server store's run its cache let go since (pruned) is
    fetched again by its run key (``store.local_path``); any other folder is taken as it is."""
    if getattr(store, "cache_dir", None) is None or key is None or run_dir.is_dir():
        return run_dir
    return outbox_reads.local_path(store, replace(key, name=""))


def names(record: dict) -> list[str]:
    """The run's pictures kept beside its record, by their ``/`` path in the run, once each."""
    found = {
        att.file.replace("\\", "/")
        for att in run_record.attachments(record)
        if att.file and not att.data and is_picture(att)
    }
    return sorted(found)


def cached(at: Path, name: str) -> Path | None:
    """The picture *name* in the folder *at* (an entry, a run's folder) when it is there."""
    path = file_in(at, name)
    return path if path.is_file() else None


def fetch(
    store: EvidenceStore | None,
    key: EvidenceKey | None,
    run_dir: Path,
    at: Path,
    name: str,
    ctx: OpContext | None = None,
) -> Path:
    """The picture *name* of the run in *run_dir* (:func:`read`) put in the entry *at*: its file
    there. An OSError when it cannot be read; a picture that cannot be put there (this disk full)
    is left out, and its file on the share is the answer."""
    return put(at, name, read(store, key, run_dir, name, ctx)) or file_in(run_dir, name)


def read(
    store: EvidenceStore | None,
    key: EvidenceKey | None,
    run_dir: Path,
    name: str,
    ctx: OpContext | None = None,
) -> bytes:
    """The picture *name* of the run in *run_dir*, read where the run is now
    (:func:`outbox_reads.read_file`)."""
    return outbox_reads.read_file(store, file_in(run_dir, name), [key], ctx)


def file_in(folder: Path, name: str) -> Path:
    """The file *name* (a ``/`` path in a run) in *folder*, looked at nowhere."""
    return folder.joinpath(*safe_relative(name, "posix"))


def put(at: Path, name: str, data: bytes) -> Path | None:
    """*data* as the picture *name* in the entry *at* (the write makes it the entry used last, and
    is a write of this PC's cache, :func:`evidence_remote_cache.written`); None when this disk
    refused it."""
    target = file_in(at, name)
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        (at / PICTURES_MARK).touch()
        atomic_write.write_bytes(target, data)
    except OSError as exc:
        log.info("Picture %s is not kept on this PC: %s", name, exc)
        return None
    written(at, len(data))
    return target


def sources(
    store: EvidenceStore | None, key: EvidenceKey | None, run_dir: Path, record: dict
) -> dict[str, str]:
    """WORKER: where each picture of the run in *run_dir* shows from in a page of this PC's view
    (the Generate Report window's preview): its copy on this PC when there, else its file where
    the run is (the view reads it: nothing is looked at on the screen's thread)."""
    at = entry(store, key, run_dir) if copied(store) else None
    shown = {}
    for name in names(record):
        local = cached(at, name) if at is not None else None
        shown[name] = file_url(local if local is not None else file_in(run_dir, name))
    return shown


@dataclass(frozen=True)
class PagePictures:
    """A run's page's pictures (Test details › Results): where each one shows from at once
    (``sources``, ``{name: src}``: its file on this PC, or the box shown while it is read), the
    ones the run lost (``missing``, ``{name: why}``), and the ones still to read (``boxes``,
    ``{name: its box}``) from the run's folder into this PC's entry; ``held``: the cache entry the
    page shows files of, held until the page goes (:func:`evidence_remote_cache.release`)."""

    sources: dict[str, str]
    missing: dict[str, str]
    boxes: dict[str, str]
    store: EvidenceStore | None
    key: EvidenceKey | None
    run_dir: Path
    at: Path | None  # this PC's entry of the run's pictures; None: its folder is on this disk
    held: Path | None


def for_page(
    store: EvidenceStore | None,
    key: EvidenceKey | None,
    run_dir: Path,
    record: dict,
    page: int,
    lost: Mapping[str, str] | None = None,
) -> PagePictures:
    """WORKER: the pictures of the run in *run_dir* (its *record*) as its page *page* shows them:
    from this PC's disk when they are there (the run's folder on this disk, or its entry here),
    else a box each (:func:`report_evidence.loading_src`), read after the page shows
    (:func:`read_boxes`); one the run lost (*lost*, as a read of it found) or that is not in its
    folder on this disk says so at once. The cache entry the page shows files of is held."""
    at = entry(store, key, run_dir) if copied(store) else None
    shown = at if at is not None else run_dir
    held = shown if shown.is_relative_to(default_cache_dir()) else None
    if held is not None:
        hold(held)
        used(held)
    if at is None:  # a server store's run its cache let go since: fetched again
        try:
            shown = run_dir = refetched(store, key, run_dir)
        except BaseException:  # the page is not drawn: what it held goes
            release(held)
            raise
    found, missing, boxes = {}, {}, {}
    for name in names(record):
        if lost and name in lost:
            missing[name] = lost[name]
            continue
        local = cached(shown, name)
        if local is not None:
            found[name] = file_url(local)
        elif at is not None:
            found[name] = boxes[name] = loading_src(page, name)
        else:
            missing[name] = NOT_FOUND
    return PagePictures(found, missing, boxes, store, key, run_dir, at, held)


def read_boxes(pictures: PagePictures, landed: Callable[[str, str, str], None]) -> None:
    """WORKER: each picture shown as a box, read and kept on this PC, one after the other:
    ``landed(box, src, "")`` with its file, or ``landed(box, "", text)`` with the sentence a picture
    that cannot be read shows (``File missing: … (why)``)."""
    if pictures.at is None:  # no box: every picture shows from this disk
        return
    for name, box in pictures.boxes.items():
        try:
            path = fetch(pictures.store, pictures.key, pictures.run_dir, pictures.at, name)
            landed(box, file_url(path), "")
        except FileNotFoundError:
            landed(box, "", missing_text(name, NOT_FOUND))
        except (OSError, EvidenceError) as exc:
            log.info("Picture %s is not read: %s", name, exc)
            landed(box, "", missing_text(name, UNREACHABLE))


def _kept_here(at: Path, name: str) -> bytes | None:
    """The copy this PC keeps of a share's run's picture *name* in the entry *at*; None when it
    is not there to read."""
    local = cached(at, name)
    if local is not None:
        try:
            return local.read_bytes()
        except OSError:  # pruned meanwhile
            pass
    return None


@contextmanager
def reading(
    store: EvidenceStore | None, rows: Sequence[dict], read: Callable[[Path], bytes]
) -> Iterator[Callable[[Path], bytes]]:
    """The report's picture reader while the report is drawn: a picture of a row's run — the run
    its row was read from (``_key``), never the test's run now — is taken from this PC's copy of a
    share's run (:func:`_kept_here`), else read with *read* (and, for a share's run, kept here for
    the next report; a server store's run its cache let go since is fetched again by the row's
    run). The entries it reads are held until it ends."""
    entries: dict[Path, tuple[Path, EvidenceKey]] = {}
    for row in rows:
        folder, key = row.get("_result_dir"), row.get("_key")
        at = entry(store, key, Path(folder)) if folder else None
        if at is not None:
            entries[Path(folder)] = (at, key)
            hold(at)
            used(at)
    copies = copied(store)

    def picture(path: Path) -> bytes:
        for folder, (at, key) in entries.items():
            if path.is_relative_to(folder):
                name = path.relative_to(folder).as_posix()
                data = _kept_here(at, name) if copies else None
                if data is None:
                    data = _read_again(read, path, store, key, folder)
                    if copies:
                        put(at, name, data)
                return data
        return read(path)

    try:
        yield picture
    finally:
        for at, _key in entries.values():
            release(at)


def _read_again(
    read: Callable[[Path], bytes],
    path: Path,
    store: EvidenceStore | None,
    key: EvidenceKey,
    folder: Path,
) -> bytes:
    """*path* read; for a server store's run whose folder its cache let go since, read once more
    after the run is fetched again (:func:`refetched`)."""
    try:
        return read(path)
    except FileNotFoundError:
        if getattr(store, "cache_dir", None) is None or folder.is_dir():
            raise
        refetched(store, key, folder)
        return read(path)
