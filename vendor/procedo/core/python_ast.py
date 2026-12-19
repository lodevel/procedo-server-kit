"""Python source read with ``ast`` in a child process, never in this one.

A parse holds this process's GIL for as long as it runs: a 200-step test.py (146 KB) took 70-90 ms
on the owner's PC, cold, and the window stalled that long while a worker parsed it after a save.
In a child, the parse holds the child's GIL only. One child (``_python_ast_child.py``, run as a
script: ``python -I -S``), started at the first read and kept (starting one costs ~0.3 s on
Windows), reads one source at a time, whatever thread asks: a file's import statements
(:func:`imports`), a module's top-level assignments of some names (:func:`assignments`), a
generated test's ``INVENTORY`` (:func:`inventory`).

A file's imports are kept for the last files read: a run's start reads the bytes the test's
release state read when the test was shown (both on workers).
"""

from __future__ import annotations

import ast
import atexit
import functools
import json
import os
import subprocess
import threading
from collections.abc import Collection
from pathlib import Path
from typing import Any

from .python_runtime import child_python

_CHILD = Path(__file__).with_name("_python_ast_child.py")
#: How the child is started: this module's own reference, so a test that fakes
#: ``subprocess.Popen`` for a run's child never fakes this one.
_POPEN = subprocess.Popen
#: How long the child may take to answer one request: a 200-step test.py's parse takes ~0.1 s on the
#: owner's PC and a child's start up to 2 s on a busy one (round W2-FC's probes, load 13). One
#: silent that long is hung: it is ended, and the caller reads without it.
_ANSWER_S = 10.0


class _Child:
    """The child process, started when first asked and again once it stopped; one request at a
    time."""

    def __init__(self) -> None:
        self._proc: subprocess.Popen | None = None
        self._lock = threading.Lock()

    def ask(self, request: dict) -> Any:
        """The child's answer to *request*; OSError when it gives none: it stopped, or it gave
        none within ``_ANSWER_S`` (it is ended then; the next request starts another)."""
        line = json.dumps(request).encode() + b"\n"
        with self._lock:
            if self._proc is None or self._proc.poll() is not None:
                self._proc = _POPEN(
                    [child_python(), "-I", "-S", str(_CHILD)],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
                )
            proc, answer = self._proc, []

            def exchange() -> None:  # the write too: a child that reads nothing blocks it
                try:
                    proc.stdin.write(line)
                    proc.stdin.flush()
                    answer.append(proc.stdout.readline())
                except (OSError, ValueError):  # it stopped; ValueError: its pipes were closed
                    pass

            talk = threading.Thread(target=exchange, daemon=True)
            talk.start()
            talk.join(_ANSWER_S)
            if not answer or not answer[0]:
                self.stop()  # ends the exchange too: the child's pipes break
                raise OSError("the process that reads Python files stopped or does not answer")
            return json.loads(answer[0])

    def stop(self) -> None:
        proc, self._proc = self._proc, None
        if proc is not None:
            proc.kill()
            proc.wait()
            for pipe in (proc.stdin, proc.stdout):
                try:
                    pipe.close()
                except OSError:  # bytes still unwritten to a child that is gone
                    pass


_child = _Child()
atexit.register(_child.stop)


@functools.lru_cache(maxsize=16)
def imports(data: bytes) -> list[ast.Import | ast.ImportFrom] | None:
    """The import statements of a Python file's *data* (its bytes, read in the encoding it
    declares), wherever they stand (in a function, under an ``if``), as ``ast`` nodes without
    positions — the same list for the same bytes, never to be changed; None when it does not
    parse. OSError when the child cannot read it."""
    found = _child.ask({"imports": data.decode("latin-1")})
    if found is None:
        return None
    return [
        ast.Import([ast.alias(n) for n in names])
        if level is None
        else ast.ImportFrom(module, [ast.alias(n) for n in names], level)
        for module, names, level in found
    ]


def assignments(text: str, names: Collection[str]) -> list[tuple[str, int, int, str]] | None:
    """Each top-level ``NAME = value`` (or ``NAME: TYPE = value``) of one of *names* in the
    module *text*, in order: the name, where the statement starts and ends in *text* (offsets)
    and its value's source; None when *text* does not parse. OSError when the child cannot read
    it."""
    found = _child.ask({"text": text, "names": sorted(names)})
    return None if found is None else [tuple(one) for one in found]


def inventory(text: str) -> list[tuple[Any, dict]]:
    """The entries of the generated test *text*'s ``INVENTORY``, ``(name, bench)`` each, as
    ``_python_ast_child.inventory`` reads them ([] when it does not parse or has none) — the
    same values, carried back as their ``repr``. OSError when the child cannot read it;
    ValueError for a value whose ``repr`` is no literal (``1e999``: ``inf``)."""
    return ast.literal_eval(_child.ask({"inventory": text}))
