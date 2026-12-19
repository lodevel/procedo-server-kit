"""A code test's instruments: the plug classes its loaded test plugs, each one instrument Bench
lists, configures and hands its plug at run time, as a text test's (owner 2026-12-07: an OpenHTF
test's instruments are given to its phases as arguments, never read from its source).

The project's TOOLS engine loads the test as the Check does, in a child process, every instrument
blocked (``code_test_instruments``: ``{id: {"plug", "pack", "type", "subtype"}}``), from a copy
of the files that run (``run_provenance.code_documents``: a release's too) laid out as its run
folder, in the app's temp space (``temp_root``). What it answered is kept by those files and the
project's bundle, a draft's and its release's each: a new address or Manual | Remote never loads
it again. A test that does not load, or an engine that could not answer, is asked again next
time (a pack installed since may be what it lacked). OFF the GUI thread only.
"""

from __future__ import annotations

import tempfile
import threading
from collections.abc import Mapping
from pathlib import Path

from . import equipment_settings, run_provenance, temp_root
from .code_test_check import DEADLINE_S
from .display_snapshot import NO_ENVIRONMENT, environment_missing, tools_answer

_lock = threading.Lock()
#: (A project, what a code test was loaded from: its files' digest and the bundle's key) -> its
#: instruments: a test's draft and its release (a run of the latest release) each kept.
_kept: dict[tuple[Path, tuple], dict] = {}


class Unanswered(OSError):
    """The engine did not answer (no environment yet, busy past its deadline): asked again at the
    next read, where a test that does not load is kept until its files change."""


def of(project_root: Path, docs: Mapping[str, bytes], bundle: tuple) -> dict[str, dict]:
    """``{id: {"plug", "pack", "type", "subtype"}}`` of the instruments the code test whose files
    are *docs* (by their names in its run folder) plugs, on the project's bundle *bundle* (its key,
    ``display_snapshot.kept_bundle_key``, read once by the caller for all the tests it asks of);
    OSError saying why when it does not load, :class:`Unanswered` when the engine could not
    answer."""
    root = Path(project_root)
    loaded = {name: data for name, data in docs.items() if name != equipment_settings.FILE}
    key = (root, (run_provenance.code_digest(loaded), bundle))
    with _lock:
        kept = _kept.get(key)
    if kept is not None:
        return kept
    if environment_missing(root):  # no copy written for an ask that would only be refused
        raise Unanswered(NO_ENVIRONMENT)
    with tempfile.TemporaryDirectory(dir=temp_root.root(), ignore_cleanup_errors=True) as folder:
        for name, data in loaded.items():
            try:  # a release's names come from a file anyone may edit: a run's names alone
                path = run_provenance.run_file(Path(folder), name)
            except run_provenance.BadRunName as exc:
                raise OSError(f"The test's files cannot be loaded: {exc}") from exc
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        spec = {"op": "code_test_instruments", "folder": folder}
        answer = tools_answer(root, spec, deadline=DEADLINE_S)
    if not answer.get("ok"):
        raise Unanswered(answer.get("error") or "The engine did not answer.")
    if answer["error"]:
        raise OSError(answer["error"])
    with _lock:
        _kept[key] = answer["instruments"]
    return answer["instruments"]
