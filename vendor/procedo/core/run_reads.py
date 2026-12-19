"""One pass over one test's run: the reader behind the list badges, the report
preview and the generated report — and the report's per-test rows built from it —
and one test's runs as its history lists them (:func:`read_history`). Runs still
waiting in this PC's outbox are read through :mod:`outbox_reads`.

Qt-free. The result payload is opened where ``EvidenceStore.local_path`` put it (an
immutable generation); the run annotation is mutable, so it is always read through
the store. :func:`evidence_store.read_each` runs the reader for many tests at once.
"""

from __future__ import annotations

import itertools
import json
import logging
import threading
from collections import OrderedDict
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from types import MappingProxyType
from typing import Any, NamedTuple

from . import (
    outbox_reads,
    run_pictures,
    run_provenance,
    run_record,
    run_texts,
    run_version,
    test_release,
)
from .evidence_missing import UNREACHABLE, missing_files
from .evidence_shared_layout import know_runs, listed_runs
from .evidence_shared_manifest import MANIFEST
from .evidence_store import (
    RESULT_FILE,
    EvidenceError,
    EvidenceKey,
    EvidenceStore,
    OpContext,
    read_each,
    store_operation,
)
from .evidence_store_fs import read_json_file
from .result_annotations import load_result_metadata

log = logging.getLogger(__name__)


@dataclass
class RunRead:
    """One test's run as :func:`read_run_files` read it, in one pass: each part is its
    answer or the error that stopped it, so every consumer keeps its own rule for it."""

    result: Any = None  # the run record (``results.json``); None when no path was given
    result_error: Exception | None = None
    #: Where the record was read: the path given, or the store's copy once the run's upload took
    #: this PC's (:func:`outbox_reads.read_where_it_is`) — the run's other files are read beside it.
    path: Path | None = None
    log: str | None = None  # ``console.log`` beside it, when asked for and not blank
    #: The run's files that are not there to show, by name with why (``evidence_missing``),
    #: when asked for: a run that lost a picture is still read, the picture named here.
    missing: dict[str, str] = field(default_factory=dict)
    meta: dict | None = None  # the run annotation, normalised (``load_result_metadata``)
    meta_error: Exception | None = None
    #: What the run ran (``run_version.what_ran``), when a report asked for it; None: not kept,
    #: or not read (``ran_error`` then says why).
    ran: run_version.Ran | None = None
    #: Why what the run ran could not be read (its folder did not answer, a file of its copy is
    #: missing or unreadable, the store did not answer for the run's files); None: read, or the
    #: run kept nothing.
    ran_error: Exception | None = None
    #: The test's latest release now (``test_release.latest``), when a report asked for it.
    latest: int | None = None


def read_run_files(
    store: EvidenceStore | None,
    result_path: Path | None,
    key: EvidenceKey | None,
    *,
    log: bool = False,
    missing: bool = False,
    needs_result: bool = False,
    meta: bool = True,
    ctx: OpContext | None = None,
) -> RunRead:
    """Every file of one run that a badge or a report reads: the result payload at
    ``result_path`` (+ its ``console.log`` with ``log``, + which of the run's files are
    missing with ``missing``) and — with ``meta`` — the run annotation of the run ``key``
    names. Each file is read where it is now (:func:`outbox_reads.read_where_it_is`), the
    others beside the record (``RunRead.path``).
    ``needs_result`` (a badge): no annotation is read when the payload asked for is missing
    or unreadable; a report reads every test's."""
    out = RunRead()
    if result_path is not None:
        where = result_path
        try:
            raw, where = outbox_reads.read_where_it_is(
                store, result_path, [key], ctx, Path.read_bytes
            )
            out.result = run_record.require(json.loads(raw))
        except Exception as exc:
            out.result_error = exc
        else:  # what the run holds beside its record: the verdict read is kept without it
            try:
                if log:
                    out.log = _console_log(store, where.parent / "console.log", key, ctx)
                if missing:  # a file found missing may have gone up since
                    out.missing = kept_files(store, where.parent, key, None, ctx)[1]
            except EvidenceError as exc:  # gone up, and the store did not answer for its copy
                out.ran_error = exc
                out.missing = dict.fromkeys(run_pictures.names(out.result), UNREACHABLE)
        out.path = where
    if meta and key is not None and not (needs_result and out.result_error is not None):
        _annotation(out, store, key, ctx)
    return out


def _annotation(
    out: RunRead, store: EvidenceStore | None, key: EvidenceKey, ctx: OpContext | None
) -> None:
    """The run's annotation into *out*, or the error that stopped its read."""
    try:
        out.meta = load_result_metadata(store, key, ctx)
    except Exception as exc:
        out.meta_error = exc


def read_run(
    store: EvidenceStore | None,
    result_path: Path | None,
    key: EvidenceKey | None,
    project_root: Path | None,
    test: str,
    *,
    meta: bool = True,
    ctx: OpContext | None = None,
    texts: run_texts.RunTexts | None = None,
) -> RunRead:
    """One test's run as a report reads it: :func:`read_run_files` (the record, its console log,
    its files missing; the annotation with ``meta``) then what it ran and the test's latest
    release (:func:`read_what_ran`). What never changes of the run is taken from *texts* when it
    is kept there (:mod:`run_texts`), and kept there once read whole from the store — never a run
    still waiting in this PC's outbox (read from this disk, and moved by its upload), nor one a
    file of which the storage did not answer for (the next read asks again); the annotation and
    the latest release, which change, are read every time — the annotation read is kept beside
    the run's text (:meth:`run_texts.RunTexts.annotate`), for its page to show at once."""
    at = run_texts.slot(store, key) if texts is not None and result_path is not None else None
    begun = texts.drops if texts is not None else 0  # a drop meanwhile: this read keeps nothing
    kept = texts.get(at) if texts is not None else None
    if kept is not None and key is not None:  # kept: texts is given
        run = RunRead(
            result=kept.result(), path=kept.path, log=kept.log, missing=dict(kept.missing)
        )
        if meta:
            _annotation(run, store, key, ctx)
            texts.annotate(at, run.meta, begun)
        run.ran, run.latest = kept.what_ran(), release_now(project_root, test)
        return run
    run = read_run_files(store, result_path, key, log=True, missing=True, meta=meta, ctx=ctx)
    if run.ran_error is not None:  # the store did not answer for the run's files: not asked again
        run.latest = release_now(project_root, test)
    elif run.result_error is None and run.path is not None:
        run.ran, run.latest, run.ran_error = read_what_ran(
            run.result, run.path, project_root, test, store=store, key=key, ctx=ctx
        )
        outbox = getattr(store, "outbox", None)
        waiting = outbox is not None and run.path.is_relative_to(outbox)
        # Kept under its run only: a folder named after another run is never taken for it.
        own = key is not None and run.path.parent.name == key.run_id
        unanswered = UNREACHABLE in run.missing.values()
        if own and not (texts is None or run.ran_error or waiting or unanswered):
            text = run_texts.text_of(run.result, run.path, run.log, run.missing, run.ran)
            texts.put(at, text, begun)
            texts.annotate(at, run.meta, begun)
    return run


_NONE: Mapping[str, Any] = MappingProxyType({})


class HistoryRow(NamedTuple):
    """One run as :func:`read_history` read it; a view paints it without reading anything."""

    path: Path  # its result file, where it is now
    data: Any  # its record, or the typed error of a run whose result cannot be read
    archive_name: str | None  # None for the current run, else its run id
    run_id: str
    meta: dict | None  # its annotations
    pending: bool  # still waiting in this PC's outbox for its upload
    #: Its files that are not there to show, ``{name: why}`` (``evidence_missing``).
    missing: Mapping[str, str] = _NONE
    #: What produced it (``run_provenance.made``): bundle, definition, test version.
    made: Mapping[str, Any] = _NONE


@dataclass(frozen=True)
class History:
    """One test's runs as a read left them: its rows, and the manifests of the committed runs
    its listing found (run id -> manifest) — what the next read of the test starts from."""

    rows: list[HistoryRow]
    manifests: dict[str, dict]


#: How many tests' runs :class:`KnownRuns` keeps (the ones read or shown last).
KEPT_TESTS = 64


class KnownRuns:
    """Each test's runs as their last read left them (:func:`read_history`), by store identity,
    project, board and test: what the next read of the test starts from, and what a view shows
    while that read runs. The evidence workers and the GUI thread share it, under one lock.

    At most :data:`KEPT_TESTS` tests are kept, the ones read or shown last: a bench that goes
    through many boards in a day would otherwise keep every run record it ever showed. A test
    no longer kept is read in full again, as after F5."""

    def __init__(self, limit: int | None = None) -> None:
        self._limit = KEPT_TESTS if limit is None else limit
        self._reads: OrderedDict[tuple[str, str, str, str | None], History] = OrderedDict()
        self._lock = threading.Lock()

    @staticmethod
    def _slot(store: EvidenceStore, key: EvidenceKey) -> tuple[str, str, str, str | None]:
        return store.io.identity, key.project_id, key.board, key.test_id

    def last(self, store: EvidenceStore, key: EvidenceKey) -> History | None:
        slot = self._slot(store, key)
        with self._lock:
            history = self._reads.get(slot)
            if history is not None:
                self._reads.move_to_end(slot)  # shown again: the last one let go
            return history

    def keep(self, store: EvidenceStore, key: EvidenceKey, history: History) -> None:
        slot = self._slot(store, key)
        with self._lock:
            self._reads[slot] = history
            self._reads.move_to_end(slot)
            while len(self._reads) > self._limit:
                self._reads.popitem(last=False)  # the test read or shown longest ago

    def forget(self) -> None:
        """Every test's runs are read again in full, and none is shown first."""
        with self._lock:
            self._reads.clear()


def read_history(
    store: EvidenceStore,
    key: EvidenceKey,
    ctx: OpContext,
    known: History | None = None,
    just_read: RunRead | None = None,
) -> History:
    """One test's runs as Test details and the detail panel list them, newest first: the
    store's and this PC's still waiting for their upload, read from this PC (``pending``;
    an :func:`outbox_reads.offline_context`: only those). ``data`` is the typed error for a run whose result
    cannot be read (the row is listed and deletable, never loaded, no annotations; a result file
    that is no run record: :class:`run_record.NotARecord`); a
    run WITHOUT a result (legacy: an archive dir holding none) has no row. The
    annotations ride the row, and so do the run's missing files and what produced it (its version),
    so a view never reads the store or the run's folder to paint.

    One operation of the store's tree (each folder listed once), each run's manifest opened
    once. ``known``, the last read of the same test from the same store: a committed run it
    read is not read again — a committed generation never changes — so only the listing, the
    pointer and the annotations are; a run read from this PC or unreadable then is read again, and
    so are the files of one that missed some (a server store fetches them again). ``just_read``,
    the run ``key`` names as read a moment ago (:func:`read_run_files`: Test details' header read
    its verdict from it): its record and its annotation are not read again."""
    p, s, t = key.project_id, key.board, key.test_id
    reuse: dict[str, HistoryRow] = {}
    if known is not None:
        know_runs(ctx, p, s, t, known.manifests)
        reuse = {
            r.run_id: r
            for r in map(as_row, known.rows)
            if not r.pending and isinstance(r.data, dict)
        }
    rows: list[HistoryRow] = []
    with store_operation(store, ctx):
        runs = outbox_reads.list_runs(store, p, s, t, ctx=ctx)  # first: its manifests serve all
        manifests = listed_runs(ctx, p, s, t)
        head = outbox_reads.current_run(store, p, s, t, ctx=ctx)
        current_id = head.run_id if head is not None else None
        for run, pending in runs:
            if ctx.cancel.is_set():
                break
            current = run.run_id == current_id
            row_key = replace(key, run_id=run.run_id, name=RESULT_FILE)
            read = None if pending else reuse.get(run.run_id)
            just = just_read if run.run_id == key.run_id else None
            if just is not None and not isinstance(just.result, dict):
                just = None  # read again: the row says why it cannot be read
            if read is not None:
                path, data = read.path, read.data
                if read.missing:  # a server store fetches what it may again (look_again)
                    path = outbox_reads.local_path(store, row_key, ctx=ctx)
            elif just is not None:
                data, path = just.result, outbox_reads.local_path(store, row_key, ctx=ctx)
            else:
                try:
                    data = _history_record(store, key, run.run_id, ctx)
                except EvidenceError as exc:
                    if exc.kind == "not_found":
                        continue
                    data = exc
                path = outbox_reads.local_path(store, row_key, ctx=ctx)
            if not isinstance(data, dict):
                meta = None
            elif just is not None and just.meta_error is None:
                meta = just.meta
            else:
                meta = load_result_metadata(store, replace(row_key, name=path.name), ctx)
            if read is not None and not read.missing:
                missing, made = read.missing, read.made
            elif isinstance(data, dict):
                listed = manifests.get(run.run_id)
                manifest, lost, _ = kept_files(store, path.parent, row_key, listed, ctx)
                missing = MappingProxyType(lost)
                made = MappingProxyType(run_provenance.made(manifest, data))
            else:
                missing, made = _NONE, _NONE
            rows.append(
                HistoryRow(
                    path,
                    data,
                    None if current else run.run_id,
                    run.run_id,
                    meta,
                    pending,
                    missing,
                    made,
                )
            )
    return History(rows, listed_runs(ctx, p, s, t))


def kept_files(
    store: EvidenceStore | None,
    folder: Path,
    key: EvidenceKey | None,
    listed: dict | None,
    ctx: OpContext | None,
) -> tuple[dict, dict[str, str], Path]:
    """``(manifest, missing files, the folder they were read in)`` of the run in *folder*,
    where the run ``key`` names is now (:func:`outbox_reads.read_where_it_is`: a manifest not
    there or a file missing reads the store's copy once its upload took this PC's) — the one
    rule of the report, History and Test details › Results. *listed*: its manifest as the
    store's listing read it, else it is read here (a pending run, or a store whose listing kept
    none)."""

    def read(where: Path) -> tuple[dict, dict[str, str]]:
        manifest = (
            listed if listed is not None and where == folder else read_json_file(where / MANIFEST)
        )
        return manifest, missing_files(where, manifest)

    (manifest, missing), where = outbox_reads.read_where_it_is(
        store, folder, [key], ctx, read, lambda found: not found[0] or bool(found[1])
    )
    return manifest, missing, where


def as_row(row: tuple) -> HistoryRow:
    """*row* as a :class:`HistoryRow`; a plain tuple of its first six fields too."""
    return row if isinstance(row, HistoryRow) else HistoryRow(*row)


def _history_record(store: EvidenceStore, key: EvidenceKey, run_id: str, ctx: OpContext) -> Any:
    """The run's record — or, for a result file that is no run record, the typed error that says
    so."""
    data = outbox_reads.read_run(store, key.project_id, key.board, key.test_id, run_id, ctx=ctx)
    try:
        return run_record.require(data)
    except run_record.NotARecord as exc:
        return exc


def _console_log(
    store: EvidenceStore | None, path: Path, key: EvidenceKey | None, ctx: OpContext | None
) -> str | None:
    """The run's console log, optional in the report: attached only if readable."""
    try:
        text = outbox_reads.read_file(store, path, [key], ctx).decode("utf-8")
    except FileNotFoundError:
        return None
    except OSError:
        log.debug("Could not read console log %s", path, exc_info=True)
        return None
    return text if text.strip() else None


#: What a test shows in place of its verdict when its result cannot be read (Bench and the report).
UNREADABLE = "\u26a0 unreadable"


#: A report row's key, kept in the report's record: why what its run ran could not be read
#: (``RunRead.ran_error``); its steps are the test's as it is now, and the card says so
#: (``run_version.report_fields``).
RAN_UNREAD = "ran_unread"
#: The same reason in full, path included, for the question asked before the report is written
#: (:mod:`report_unread`): a ``_`` key, never in the report's record.
RAN_UNREAD_SAID = "_ran_unread_said"


def cannot_read(error: Exception) -> str:
    """What a report says for a run whose result cannot be read."""
    return f"Cannot read result: {error}"


def _procedure_steps(proc: Any, project_root: Path | None) -> list:
    """The procedure's steps: from the display snapshot, else the project's engine (never on the
    GUI thread: :mod:`pack_extractors`); ``[]`` when neither answers or reading them failed."""
    from . import pack_extractors

    try:
        return pack_extractors.extract_steps_as_dicts(
            proc.load_procedure_data(), project_path=project_root
        )
    except Exception:  # any failure of the extraction: the report shows the run without them
        log.debug("Steps of %s not read", proc.name, exc_info=True)
        return []


def report_entry(
    proc: Any,
    result: dict,
    result_path: Path,
    project_root: Path | None,
    ran: run_version.Ran | None = None,
    latest: int | None = None,
) -> dict:
    """One test's report row from its run record: its verdict, the record, its steps, the run
    folder its attachments are read from (``result_path``'s) and the test's latest release now
    (``current_version``, *latest* else the one the procedure was read with: a run of an
    earlier one says so). The steps are what ran (*ran*: ``as_ran`` then says so); for a run
    that kept nothing to show, the procedure's as the project holds it now. When they cannot
    be read here (a code test, the preview on the GUI thread before the snapshot holds them),
    the steps its run recorded."""
    if ran is None:  # nothing kept to show: the procedure as the project holds it now
        steps = _procedure_steps(proc, project_root)
    else:
        steps = _ran_steps(proc, ran, project_root)
    entry = {
        "name": proc.name,
        "verdict": run_record.verdict(result) or "UNKNOWN",
        "result": result,
        "steps": steps or run_record.steps(result),
        "_result_dir": str(result_path.parent),
        "current_version": latest if latest is not None else getattr(proc, "test_version", None),
    }
    return {**entry, "as_ran": True} if ran is not None else entry


def _ran_steps(proc: Any, ran: run_version.Ran, project_root: Path | None) -> list:
    """The steps of the ``procedure.json`` that ran: the procedure's own read when they are the
    same document (the snapshot answers), else the project's engine (never on the GUI thread);
    ``[]`` for a code test or a document that does not parse or cannot be read here."""
    if ran.procedure is None:
        return []
    try:
        doc = json.loads(ran.procedure.decode("utf-8-sig"))
    except ValueError:
        return []
    try:
        current = proc.load_procedure_data()
        if doc == current:  # the procedure's own document: it is the one the snapshot knows
            doc = current
    except Exception:  # the project's procedure cannot be read: what ran is asked for alone
        log.debug("The procedure of %s not read to compare", proc.name, exc_info=True)
    from . import pack_extractors

    try:
        return pack_extractors.extract_steps_as_dicts(doc, project_path=project_root)
    except Exception:  # any failure of the extraction: the run's recorded steps instead
        log.debug("Steps of what %s ran not read", proc.name, exc_info=True)
        return []


def what_ran(
    made: Mapping,
    project_root: Path | None,
    run_dir: Path,
    record: object,
    store: EvidenceStore | None,
    key: EvidenceKey | None,
    ctx: OpContext | None = None,
    kept: run_version.Kept | None = None,
) -> run_version.Ran | None:
    """``run_version.what_ran`` of the run in *run_dir* (*made*: what it recorded, *record*:
    its ``results.json``), read where the run ``key`` names is now
    (:func:`outbox_reads.read_where_it_is`): a read that failed, or that found nothing although
    the run recorded a version, reads the store's copy once its upload took this PC's. Raises
    the OSError of a run that cannot be read where it is, the EvidenceError of a store that did not
    answer for its copy. The report, Test details › Results
    and the version chip's "What ran" all read it here. *kept*: *run_dir*'s manifest and files
    missing as :func:`kept_files` read them: not read again there."""
    ran, _ = outbox_reads.read_where_it_is(
        store,
        run_dir,
        [key],
        ctx,
        lambda folder: run_version.what_ran(
            made, project_root, folder, record, kept if folder == run_dir else None
        ),
        lambda found: found is None and run_version.of(made).known,
    )
    return ran


def read_what_ran(
    result: Any,
    result_path: Path | None,
    project_root: Path | None,
    test: str,
    *,
    strict: bool = False,
    store: EvidenceStore | None = None,
    key: EvidenceKey | None = None,
    ctx: OpContext | None = None,
    kept: run_version.Kept | None = None,
    test_id: str = "",
) -> tuple[run_version.Ran | None, int | None, Exception | None]:
    """``(what the run ran, the test's latest release now, why what ran was not read)`` for a
    report's row of *result* (``result_path``: its record, where it is now) of the test named
    *test*: each None when it cannot be told or read (logged), the error None when what ran
    was read or the run kept nothing. What ran is found under the test id the run recorded.
    Reads the run's folder where the run ``key`` names is now (:func:`what_ran`) and the
    project's ``releases/``. What ran that cannot be read — its folder does not answer, a file
    of its copy is missing or cannot be read (``run_version.what_ran``) — is None with its
    reason, which a report keeps (``RunRead.ran_error``). ``strict`` (Test details › Results,
    one run's page): it raises that error instead, so the page says why rather than show the
    procedure as the project holds it now. A run that kept nothing is None with no error
    either way. *kept*: the run folder's manifest and files missing, read already
    (:func:`kept_files`); *test_id*: the test's hidden id as the project's scan read it
    (:func:`release_now`)."""
    ran = None
    why: Exception | None = None
    if not isinstance(result, dict) or result_path is None:
        return None, None, None
    made = run_provenance.made(None, result)
    try:
        run_dir = Path(result_path).parent
        ran = what_ran(made, project_root, run_dir, result, store, key, ctx, kept)
    except (OSError, EvidenceError) as exc:
        if strict:
            raise
        log.warning("What %s ran is not read: %s", test, exc)
        why = exc
    return ran, release_now(project_root, test, test_id), why


def release_now(project_root: Path | None, test: str, test_id: str = "") -> int | None:
    """The latest release of the test named *test* now (the project's ``releases/``); None when
    it cannot be told or read (logged). *test_id*: its hidden id as the project's scan read it:
    its ``test.json`` is not read for it."""
    if project_root is None:
        return None
    try:
        return test_release.latest(Path(project_root), test, test_id)
    except OSError as exc:
        log.warning("The releases of %s are not read: %s", test, exc)
        return None


def report_test_data(
    store: EvidenceStore | None,
    procedures: list,
    project_root: Path | None,
    ctx: OpContext | None = None,
    progress: Callable[[int, int], None] | None = None,
    *,
    annotations: bool = True,
    total: int = 0,
    texts: run_texts.RunTexts | None = None,
) -> tuple[list[dict], list]:
    """A report's ``test_data`` — per checked test its run record, steps and console log
    (:func:`report_entry`) and the run it is (``run``: its test id and run id); a test without
    a result is a SKIP row, and so is one whose result
    cannot be read (``unreadable`` says why), so the report's
    overall never reads PASS over it; a run whose what-ran cannot be read says why
    (:data:`RAN_UNREAD`) — and the reads behind it
    (:func:`read_run_files`; with ``annotations``, the annotation of every test that has a run
    key). Each test's files are read in one pass, several tests at once on a remote root
    (:func:`evidence_store.read_each`); the preview and the generated report both come from
    here. ``progress`` ticks once per test as its read lands, then once per test as its steps
    are extracted, out of ``total`` (default: those ``2 × tests``). *texts*: what is kept of the
    runs read already (:func:`read_run`). Each test's run is taken once, as the test names it when
    the read begins: a row is that run's alone (``_key``) — a new run of the test arriving
    meanwhile is never mixed in. ``_shown``: where each picture of the row shows from in the
    preview (:func:`run_pictures.sources`, decided here, never on the screen's thread)."""
    n = len(procedures)
    total = total or 2 * n
    landed = itertools.count(1)
    runs = [(p, p.result_key, p.result_path if p.has_result else None) for p in procedures]

    def read(run: tuple) -> Any:
        proc, key, path = run
        return read_run(
            store, path, key, project_root, proc.name, meta=annotations, ctx=ctx, texts=texts
        )

    def tick(done: int) -> None:
        if progress is not None:
            progress(done, total)

    reads = read_each(store, runs, read, ctx, lambda _i, _r: tick(next(landed)))
    test_data = []
    for i, ((proc, key, path), run) in enumerate(zip(runs, reads)):
        tick(n + i)
        if path is not None and run.result_error is None:
            entry = report_entry(  # its pictures read beside its record, where that was read
                proc, run.result, run.path, project_root, run.ran, run.latest
            )
            entry["_key"] = key
            entry["_shown"] = run_pictures.sources(store, key, run.path.parent, run.result)
            if run.log is not None:
                entry["log"] = run.log
            if run.missing:  # each shown as a placeholder where its picture would be
                entry["missing"] = run.missing
            if run.ran_error is not None:  # the steps are the test's as it is now: says why
                entry[RAN_UNREAD] = run_version.unread_reason(run.ran_error)  # no path: recorded
                entry[RAN_UNREAD_SAID] = run_version.error_text(run.ran_error)  # on screen
            if key is not None:  # where a page drawn again reads its pictures
                entry["run"] = {"test_id": key.test_id, "run_id": key.run_id}
        else:  # no result, or one that cannot be read: a SKIP row
            entry = {
                "name": proc.name,
                "verdict": "SKIP",
                "result": None,
                "steps": _procedure_steps(proc, project_root),
            }
            if run.result_error is not None:
                log.warning("Cannot read the result of %s: %s", proc.name, run.result_error)
                entry["unreadable"] = cannot_read(run.result_error)
        test_data.append(entry)
    return test_data, reads
