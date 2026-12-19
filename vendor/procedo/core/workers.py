"""The app's worker threads, Qt-free: work handed over (:func:`submit`) runs on a thread already
running, so handing it over never waits — ``Thread.start`` waits until the new thread runs, a wait
that grew with the other threads' work when the GUI thread started one per tick. They are daemon
threads: one stuck on a dead share never holds the app at its exit, and the exit never waits for
it. A :class:`Lane` runs its jobs one after the other on them.

A GUI module answers a job on the GUI thread through ``procedo.core.off_gui``, whose ``submit`` is
this one. Studio's Qt-free logic hands its work here directly. Work the app does for an action
goes through here, never through a thread of its own: the GUI-thread tripwire
(``procedo.core.gui_tripwire``) follows each job as part of the action that handed it over, and
``tests/test_untracked_threads.py`` refuses a new thread started anywhere else.
"""

from __future__ import annotations

import atexit
import collections
import logging
import threading
import time
from collections.abc import Callable
from concurrent.futures import Future, wait
from typing import Any

logger = logging.getLogger(__name__)


#: Workers at most: past it, work waits for one to be free (each read stuck on a share holds one).
MOST = 64


class Job:
    """Work handed to the workers: :meth:`is_alive` until it has run, :meth:`join` waits for it
    (a dialog's close waiting out hardware work)."""

    __slots__ = ("_done",)

    def __init__(self) -> None:
        self._done = threading.Event()

    def is_alive(self) -> bool:
        return not self._done.is_set()

    def join(self, timeout: float | None = None) -> None:
        self._done.wait(timeout)


class _Workers:
    """The app's worker threads. A job goes to a worker waiting for work; while none waits, the
    starter — a thread of its own — starts one more, so whoever hands work over never waits for
    a thread to start, and work stuck on a share never queues the rest behind it. A worker, once
    started, stays (at most :data:`MOST`).

    What holds a worker for long: a serial console's reader and a BLE scan for as long as they
    run, a bench session's end (its safe-off), a read stuck on a share until the system gives up
    (~20 s; at most ``evidence_worker.ABANDONED_MOST`` evidence reads at a time, and one look per
    folder watch). Everything else answers in a moment: tens of workers at most on a real
    bench. A stop (:func:`submit_urgent`) goes first; when all :data:`MOST` are held (maybe by
    what it ends) it runs on a thread of its own that ends with it: the pool stays at the cap."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._work = threading.Condition(self._lock)  # a worker waits for a job
        self._grow = threading.Condition(self._lock)  # the starter waits for a worker to start
        self._jobs: collections.deque[tuple[Callable[[], Any], str, Job, bool]] = (
            collections.deque()
        )
        self._urgent = 0  # urgent jobs waiting for a worker
        self._idle = 0  # workers waiting for a job
        self._starting = 0  # asked of the starter, not waiting yet
        self._count = 0  # workers started
        self._started = False

    def start(self) -> None:
        """Start the starter (once): at the app's start, before any window."""
        with self._lock:
            if self._started:
                return
            self._started = True
        threading.Thread(target=self._starter, name="off-gui-starter", daemon=True).start()

    def submit(self, work: Callable[[], Any], name: str, urgent: bool = False) -> Job:
        self.start()  # started already by the app's main; a bare test starts it here
        job = Job()
        with self._lock:
            if urgent:
                self._jobs.appendleft((work, name, job, True))
                self._urgent += 1
            else:
                self._jobs.append((work, name, job, False))
            if len(self._jobs) > self._idle + self._starting:
                self._grow.notify()
            self._work.notify()
        return job

    def _starter(self) -> None:
        while True:
            with self._lock:
                stop = None
                while True:
                    if len(self._jobs) > self._idle + self._starting and self._count < MOST:
                        self._starting += 1
                        self._count += 1
                        break
                    if self._urgent and self._idle + self._starting == 0:  # at the cap
                        stop = self._first_urgent()
                        break
                    self._grow.wait()
            try:
                if stop is None:
                    threading.Thread(target=self._worker, name="off-gui-idle", daemon=True).start()
                else:
                    threading.Thread(target=_run, args=stop, name=stop[1], daemon=True).start()
            except RuntimeError:  # the system refused a thread: asked again in a moment
                logger.exception("A worker could not be started")
                with self._lock:
                    if stop is None:
                        self._starting -= 1
                        self._count -= 1
                    else:
                        self._jobs.appendleft((*stop, True))
                        self._urgent += 1
                time.sleep(1)

    def _first_urgent(self) -> tuple[Callable[[], Any], str, Job]:
        """Under the lock: the urgent job first in line, taken off the queue."""
        for index, (work, name, job, urgent) in enumerate(self._jobs):
            if urgent:
                del self._jobs[index]
                self._urgent -= 1
                return work, name, job
        raise AssertionError("no urgent job waits")

    def _worker(self) -> None:
        me = threading.current_thread()
        with self._lock:
            self._starting -= 1
        while True:
            with self._lock:
                while not self._jobs:
                    self._idle += 1
                    self._work.wait()
                    self._idle -= 1
                work, name, job, urgent = self._jobs.popleft()
                self._urgent -= urgent
            me.name = name
            _run(work, name, job)
            me.name = "off-gui-idle"
            del work, job  # held no longer than the job ran (a relay goes with it)


def _run(work: Callable[[], Any], name: str, job: Job) -> None:
    """One job, on a worker or on a stop's own thread: what it raises is logged."""
    try:
        work()
    except BaseException:  # noqa: BLE001 — logged; the worker goes on
        logger.exception("%s worker failed", name)
    finally:
        job._done.set()


_workers = _Workers()


def start() -> None:
    """Start the app's workers, at the app's start (before any window): handing them work later
    never starts a thread (:func:`submit`)."""
    _workers.start()


def submit_urgent(work: Callable[[], Any], *, name: str) -> Job:
    """:func:`submit` for a stop (an abort, a server's or a program's end): it runs before the
    work waiting, and even when every worker is held, maybe by what it stops."""
    return _workers.submit(work, name, urgent=True)


def submit(work: Callable[[], Any], *, name: str) -> Job:
    """Run ``work()`` on one of the app's workers, named *name* while it runs; never waits. What
    it raises is logged. ``work`` must not hold a QObject the GUI thread may delete: it answers
    through ``off_gui.answer_to`` (or the caller uses ``off_gui.run_off_gui``)."""
    return _workers.submit(work, name)


class Lane:
    """Jobs run one after the other, in the order handed over, on the app's workers: work that
    must never interleave (two saves of one file) without a thread held for it. Each job's
    :class:`~concurrent.futures.Future` says when it ran and what it returned or raised (a
    caller that must know waits for it; :meth:`wait` for every job handed over before); a
    failure nobody waits for is logged, and the next job runs. A lane *kept_at_exit* (a writer)
    is waited out at the app's exit: what it was handed is written, as its own thread's exit
    join did."""

    def __init__(self, name: str, *, kept_at_exit: bool = False) -> None:
        self._name = name
        self._lock = threading.Lock()
        self._jobs: collections.deque[tuple[Callable[..., Any], tuple, Future]] = (
            collections.deque()
        )
        self._running = False
        self._current: Future | None = None  # the job running now
        if kept_at_exit:  # atexit runs while the (daemon) workers still do
            atexit.register(self.wait)

    def submit(self, work: Callable[..., Any], /, *args: Any) -> Future:
        """Run ``work(*args)`` after the jobs handed over before it; never waits."""
        future: Future = Future()
        with self._lock:
            self._jobs.append((work, args, future))
            if self._running:
                return future
            self._running = True
        submit(self._drain, name=self._name)
        return future

    def wait(self, timeout: float | None = None) -> None:
        """Return once every job handed over before is done (or *timeout* seconds passed): at
        once for an idle lane. It hands nothing to the workers: one waiting here may hold the
        worker its lane would need."""
        with self._lock:
            pending = [future for _work, _args, future in self._jobs]
            if self._current is not None:
                pending.append(self._current)
        wait(pending, timeout)

    def _drain(self) -> None:
        while True:
            with self._lock:
                if not self._jobs:
                    self._running = False
                    return
                work, args, future = self._jobs.popleft()
                if not future.set_running_or_notify_cancel():
                    continue  # cancelled while it waited: never run
                self._current = future
            try:
                future.set_result(work(*args))
            except BaseException as exc:  # noqa: BLE001 — handed to its future; the lane goes on
                future.set_exception(exc)
                logger.exception("%s job failed", self._name)
            with self._lock:
                self._current = None
            del work, args, future  # held no longer than it ran
