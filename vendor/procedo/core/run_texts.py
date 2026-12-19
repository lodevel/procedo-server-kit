"""What a report reads of a run that never changes — its record, its console log, its files not
there and what it ran — kept in memory once read, read ahead in the background
(:mod:`run_read_ahead`) or read for a click: the next report of the run reads none of it again
(owner 2026-11-25: Generate report and a run's page waited for the share to give all of it).

A run never changes once saved (it is addressed by its run id), so what is kept stays right;
what does change is read every time: the run's annotation (comments, verdict overrides), the
board's draft, the test's latest release. The annotation is kept beside the run as last read
(:meth:`RunTexts.annotation`) only for a run's page to show at once, which then reads it again
(owner 2026-11-26); a report never takes it. Everything kept is dropped on a board change, a
project change, F5 and when a new run of the board arrives (the owner's rule: reading ahead never
hides a change).

What is kept is a run read whole from its store (``run_reads.read_run``): a run still waiting in
this PC's outbox is read from this disk, and one a file of which the storage did not answer for
is read again, as a report always did.

Never more than :data:`CEILING` bytes (UTF-8): to keep a run, the runs used longest ago go
first, never one of the runs shown now (:meth:`RunTexts.show`); a run that does not fit beside
those is read and not kept. The read ahead stops once it is full (:meth:`RunTexts.room`). Qt-free:
the read-ahead worker, the report's worker and the GUI thread share it under one lock.
"""

from __future__ import annotations

import copy
import json
import threading
from collections import OrderedDict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType

from . import run_record, run_version
from .evidence_store import CURRENT_RUN, EvidenceKey, EvidenceStore
from .result_annotations import newest

#: The most text kept (owner 2026-11-25).
CEILING = 50 * 1024 * 1024

#: A run as kept: the store's identity, the project, the board, the test's id and the run's.
Slot = tuple[str, str, str, str, str]


@dataclass(frozen=True)
class RunText:
    """What never changes of one run, as its read found it (``run_reads.RunRead``'s parts)."""

    record: bytes  # its ``results.json`` as JSON: each read gets a record of its own
    path: Path  # where the record was read (its pictures are read beside it)
    log: str | None
    missing: Mapping[str, str]
    ran: run_version.Ran | None
    size: int  # its bytes: the record's, the log's in UTF-8, the documents'

    def result(self) -> dict:
        """The run's record, a copy of its own: whoever reads it may change it."""
        return run_record.require(json.loads(self.record))

    def what_ran(self) -> run_version.Ran | None:
        if self.ran is None:
            return None
        return run_version.Ran(dict(self.ran.documents), self.ran.release)


def slot(store: EvidenceStore | None, key: EvidenceKey | None) -> Slot | None:
    """Where the run *key* names is kept; None for a key that names no run of its own (no key,
    no test id, the test's current run whichever it is)."""
    if store is None or key is None or not key.test_id or key.run_id in (None, CURRENT_RUN):
        return None
    return store.io.identity, key.project_id, key.board, key.test_id, key.run_id


def text_of(
    result: dict,
    path: Path,
    log: str | None,
    missing: Mapping[str, str],
    ran: run_version.Ran | None,
) -> RunText:
    record = json.dumps(result).encode("utf-8")
    documents = ran.documents.values() if ran is not None else ()
    size = len(record) + len((log or "").encode("utf-8")) + sum(len(d) for d in documents)
    return RunText(record, path, log, MappingProxyType(dict(missing)), ran, size)


class RunTexts:
    """The runs' texts kept, the one used longest ago first."""

    def __init__(self, ceiling: int = CEILING) -> None:
        self.ceiling = ceiling
        self._kept: OrderedDict[Slot, RunText] = OrderedDict()
        #: Each kept run's annotation as last read: it goes with the run's text.
        self._notes: dict[Slot, dict] = {}
        self._bytes = 0
        self._shown: dict[str, frozenset[Slot]] = {}
        #: How many drops so far: a read begun before the last one keeps nothing (:meth:`put`).
        self.drops = 0
        self._lock = threading.Lock()

    def get(self, at: Slot | None) -> RunText | None:
        """The run kept at *at*, now the one used last; None when it is not kept."""
        if at is None:
            return None
        with self._lock:
            text = self._kept.get(at)
            if text is not None:
                self._kept.move_to_end(at)
            return text

    def has(self, at: Slot) -> bool:
        with self._lock:
            return at in self._kept

    def put(self, at: Slot | None, text: RunText, begun: int) -> None:
        """Keep *text* at *at*, read by a read begun at :attr:`drops` *begun* — nothing when a drop
        came since. To make room the runs used longest ago go, never one shown now; one that does
        not fit beside those is not kept, and nothing goes for it (the ceiling is never passed)."""
        if at is None:
            return
        with self._lock:
            if begun != self.drops:
                return
            shown = frozenset().union(*self._shown.values())
            beside = sum(t.size for s, t in self._kept.items() if s in shown and s != at)
            if beside + text.size > self.ceiling:
                return
            old = self._kept.pop(at, None)
            self._bytes -= old.size if old is not None else 0
            for gone in [s for s in self._kept if s not in shown]:
                if self._bytes + text.size <= self.ceiling:
                    break
                self._bytes -= self._kept.pop(gone).size
                self._notes.pop(gone, None)
            if self._bytes + text.size <= self.ceiling:
                self._kept[at] = text
                self._bytes += text.size
            else:
                self._notes.pop(at, None)

    def annotation(self, at: Slot | None) -> dict | None:
        """The annotation of the run kept at *at* as last read, a copy of its own; None when it is
        not kept."""
        with self._lock:
            meta = self._notes.get(at) if at is not None else None
        return copy.deepcopy(meta)

    def annotate(self, at: Slot | None, meta: dict | None, begun: int) -> None:
        """Keep *meta*, the annotation of the run at *at* as a read begun at :attr:`drops`
        *begun* found it, unless an older read: only beside the run's text kept, and nothing when
        a drop came since."""
        if at is None or not isinstance(meta, dict):
            return
        meta = copy.deepcopy(meta)
        with self._lock:
            if begun == self.drops and at in self._kept:
                self._notes[at] = newest(self._notes.get(at), meta)

    def room(self) -> bool:
        """Whether the read ahead may keep more: not once the ceiling is reached."""
        with self._lock:
            return self._bytes < self.ceiling

    def show(self, what: str, slots: Iterable[Slot]) -> None:
        """The runs *what* (``"board"``: the board's latest runs, ``"test"``: the open test's)
        shows now: never dropped for room."""
        with self._lock:
            self._shown[what] = frozenset(slots)

    def drop(self) -> None:
        """Everything kept goes: the next read of every run reads it again, a read going on
        keeps nothing."""
        with self._lock:
            self.drops += 1
            self._kept.clear()
            self._notes.clear()
            self._bytes = 0
            self._shown.clear()

    @property
    def size(self) -> int:
        with self._lock:
            return self._bytes
