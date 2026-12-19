"""Run a program a package brings, as a separate process, from a private copy of the package.

Someone else's script never runs inside the app: a slow or hanging one would freeze the
window, and a crash would take the app along. So a package's program (an export package's
``extract.py``, through :mod:`procedo.core.extract_child`) runs in a process of its own,
inside a :class:`~procedo.core.process_job.ProcessJob`, which Stop ends with everything it
started.

What runs is a **snapshot**: the package folder copied into a private work folder of the
app's temp space (:func:`snapshot`), its fingerprint computed over exactly the bytes copied.
A sync or a ``git pull`` while the user reads the trust question (:mod:`package_trust`) cannot
change what runs: the copy that was fingerprinted is the copy that runs. Bytecode is never copied and
never written (``-B``), so a run leaves nothing that would change the fingerprint.

The program's output and errors go into one log file in the work folder; on a failure the
user sees its end (:func:`tail`). Qt-free: everything here runs on a worker.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import shlex
import stat
import subprocess
import tempfile
import time
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from . import library_entry, package_trust, temp_root
from .paths import rmtree
from .process_job import ProcessJob
from .python_runtime import child_python

#: The folder of the app's temp space the work folders are made in.
RUNS = "package_runs"
#: The work folder's copy of the package, and its log.
PACKAGE = "package"
LOG = "output.log"
#: How much of the log a failure shows: its last lines, read from its last bytes.
TAIL_LINES = 30
TAIL_BYTES = 16 * 1024
#: The pauses before deleting a work folder again, when a file in it is still held.
_DELETE_AGAIN = (0.2, 1.0, 0.0)

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Snapshot:
    """A package copied for one run: what runs, and what its approval is kept as."""

    #: The private work folder (the copy, the log, the program's answer), deleted after the run.
    work: Path
    #: The copy of the package folder that runs.
    package: Path
    #: What a yes to it is kept as (:func:`package_trust.approval`).
    approval: str
    #: Whether the user must say yes before it runs (:func:`package_trust.must_ask`).
    ask: bool


@dataclass(frozen=True)
class Ended:
    """How the program ended: its exit code and the end of what it wrote."""

    code: int
    tail: str


class Failed(Exception):
    """A package's program failed, or what it made could not be used: the sentence to show
    (what happened, and that nothing was kept), and the end of what it wrote."""

    def __init__(self, text: str, tail: str = "") -> None:
        super().__init__(text)
        self.tail = tail


class Refused(ValueError):
    """The package cannot run as it is: a link out of its folder, another package than the
    one selected now lies in its folder, or its program is not executable. Its text says which,
    for the user."""


def snapshot(
    root: Path, kind: str, package_id: str, version: str, origin: str, title: str
) -> Snapshot:
    """The package folder *root* (*title*, a library *kind*, selected as *package_id* at
    *version*, found by discovery at *origin*) copied into a new work folder, without bytecode;
    its approval fingerprints exactly the bytes copied. On a worker.

    Raises:
        Refused: a link leads out of the folder, or its manifest now names another id or
            version: nothing is asked and nothing runs.
        OSError: the folder cannot be read or copied.
    """
    runs = temp_root.root() / RUNS
    runs.mkdir(exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix="run-", dir=runs))
    package = work / PACKAGE
    try:
        copied = _copy(root, package)
        _same_package(copied, kind, package_id, version, title)
        key = package_trust.approval(
            kind, package_id, version, library_entry.digest_of(_digests(copied), kind)[0]
        )
    except BaseException:
        discard(work)
        raise
    return Snapshot(work, package, key, package_trust.must_ask(origin, key))


def _copy(root: Path, package: Path) -> dict[str, bytes]:
    """Every file of *root* but bytecode copied into the new folder *package*, each read once:
    their bytes by relative POSIX path. A link (or a Windows junction) is followed only when it
    leads inside *root*, a folder link not at all (what it leads to is copied where it lies);
    one leading out of *root* is refused, so what runs is only the package's own files."""
    inside = os.path.realpath(root)
    copied: dict[str, bytes] = {}
    for folder, subfolders, names in os.walk(root):
        rel = Path(folder).relative_to(root)
        (package / rel).mkdir()
        kept = []
        for name in subfolders:
            if name == "__pycache__":
                continue
            if _is_link(os.path.join(folder, name)):
                _refuse_outside(Path(folder) / name, inside)
                continue  # its target is inside: copied where it lies
            kept.append(name)
        subfolders[:] = kept
        for name in names:
            if name.endswith(".pyc"):
                continue
            path = Path(folder) / name
            if path.is_symlink():
                _refuse_outside(path, inside)
            with open(path, "rb") as f:
                data = f.read()
                mode = os.fstat(f.fileno()).st_mode
            (package / rel / name).write_bytes(data)
            os.chmod(package / rel / name, stat.S_IMODE(mode))  # an executable stays executable
            copied[(rel / name).as_posix()] = data
    return copied


def _is_link(path: str) -> bool:
    isjunction = getattr(os.path, "isjunction", None)  # Python 3.12+
    return os.path.islink(path) or (isjunction is not None and isjunction(path))


def _refuse_outside(link: Path, inside: str) -> None:
    target = os.path.realpath(link)
    if os.path.commonpath([target, inside]) != inside:
        raise Refused(f"{link.name} in the package folder is a link to {target}, outside it.")


def _same_package(
    copied: Mapping[str, bytes], kind: str, package_id: str, version: str, title: str
) -> None:
    """The copied manifest names *package_id* at *version*: what the user selected and will be
    asked about is what runs. Else :class:`Refused` (the folder changed since it was listed)."""
    spec = library_entry.KINDS[kind]
    try:
        manifest = json.loads(copied[spec.manifest])
    except (KeyError, ValueError):
        manifest = None
    if not isinstance(manifest, dict):  # gone, no JSON, or JSON that is no object
        raise Refused(
            f"The folder of {title} changed on disk: its {spec.manifest} is no valid manifest "
            "any more. Choose the format again."
        )
    found = (manifest.get(spec.id_field), manifest.get(spec.version_field))
    if found != (package_id, version):
        raise Refused(
            f"The folder of {title} {version} changed on disk: it now holds {found[0]} "
            f"{found[1]}. Choose the format again."
        )


def _digests(copied: Mapping[str, bytes]) -> dict[str, tuple[str, int]]:
    """``{relative path: (sha256, size)}`` of every copied file, ``schema.json`` as copied:
    the approval counts exactly the bytes that run (:func:`library_entry.digest_of`)."""
    return {
        rel: (hashlib.sha256(data).hexdigest(), len(data)) for rel, data in sorted(copied.items())
    }


def discard(work: Path) -> None:
    """Delete the work folder *work* that :func:`snapshot` made, after the run's job was closed
    (nothing of it holds a file there any more): re-proved by its place, a ``run-`` folder of
    this process's ``package_runs`` (a link is refused by ``rmtree`` itself). A folder a
    scanner holds for a moment is tried again; one that stays is left to the next start's sweep
    (:func:`temp_root.sweep`)."""
    if work.parent != temp_root.root() / RUNS or not work.name.startswith("run-"):
        log.error("not a work folder of this process, not deleted: %s", work)
        return
    for pause in _DELETE_AGAIN:
        try:
            rmtree(work)
            return
        except FileNotFoundError:
            return
        except OSError as exc:
            last = exc
            time.sleep(pause)
    log.warning("the work folder %s stays until the next start: %s", work, last)


def python_command(*args: str) -> list[str]:
    """The app's own Python, writing no bytecode and reading UTF-8, with *args*."""
    return [child_python(), "-B", "-X", "utf8", *args]


def shown(cmd: list[str]) -> str:
    """*cmd* as this PC's command line would write it: what the trust question shows."""
    return subprocess.list2cmdline(cmd) if os.name == "nt" else shlex.join(cmd)


def run(job: ProcessJob, cmd: list[str], work: Path) -> Ended:
    """*cmd* run in *job*, in the work folder *work*, until it ends; its output and errors in
    the work folder's log. No time limit: Stop (``job.stop()``) ends it.

    Raises:
        Stopped: the job was stopped, before the program started or while it ran.
        OSError: the program could not be started.
    """
    log = work / LOG
    env = {**os.environ, "PYTHONIOENCODING": "utf-8"}
    with open(log, "wb") as output:
        proc = job.start(cmd, cwd=str(work), env=env, output=output)
    code = proc.wait()
    job.check_stopped()
    return Ended(code, tail(log))


def tail(log: Path) -> str:
    """The last :data:`TAIL_LINES` lines of *log*, read from its last :data:`TAIL_BYTES`: a
    flood of output, or one huge line that never ends, shows its end and never more."""
    with open(log, "rb") as f:
        f.seek(max(0, f.seek(0, os.SEEK_END) - TAIL_BYTES))
        data = f.read(TAIL_BYTES)  # a program still writing never makes it more
    return "\n".join(data.decode("utf-8", "replace").splitlines()[-TAIL_LINES:])
