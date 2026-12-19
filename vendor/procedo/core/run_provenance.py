"""What produced a run — Qt-free, one seam for both the manifest writer (at
publish time, which also adds it to the run's ``results.json``) and every reader that asks "is this still the version that ran?"
(the history row, the report warning).

A test's *definition* is ``tests/<test>/procedure.json``, ``test.py``, shared ``equipment.json``
and the ``functions/`` files they run: those ``test.py`` imports and
those its ``Call`` steps name (:func:`text_functions`) — a code test's, every file of its
``openhtf/`` folder and the ``functions/`` files they import (:func:`code_files`); the project's
*bundle* is whatever
:func:`project_bundle.read_active_bundle` resolves. Neither needs the evidence
store — both are pure functions of the project on disk.

A runner reads them ONCE, at the test's start (:func:`read_start`, :func:`read_code_start`): a
copy of the bytes it read is what runs — its ``test.py`` with this PC's bench values written in
(``bench_values.effective_source``: the addresses and remote/manual of THIS bench) — and the
provenance it records is taken from those same bytes and the bundle the run runs on — whatever
the share holds by the time the run is saved (another PC may regenerate the test or swap the
bundle meanwhile). The definition's hash is the project's bytes: a bench's own address never
makes a run "edited"; the run records the bench values it ran with beside it. The test's release
state (``test_release.state_of``) is read from those same bytes: a release records its number; a
draft the number of the release it comes from, as edited (``State.run_fields``). A run whose
documents no release file holds (a draft) keeps them: ``definition/<name>`` among its files
(:func:`keep_documents`), each with the role ``definition`` in its manifest — inside its record
for a project that keeps a run in one file; a run of a release keeps nothing more, its number and
fingerprint point to the release. Which documents a run reads — the test's files, or a release's
for a run told to run one — is ``run_choice.to_run``'s answer, handed in as *chosen*: a release's
documents run from the start copy as the test's files would.

A run records its test's hidden id (``test_id``, :func:`test_id_of`) beside its name, read from
the test's ``test.json`` at the run's start like the rest, never kept from the project's open.

A run records whether its bundle matched its signature when it ran (``bundle_signature``): its
bundle ref gains ``"modified": true`` when it did not, and nothing when it did (:func:`signed`).
The ref travels in the run's manifest and in its record's ``metadata.procedo``, which every
storage keeps as it was sent.
"""

from __future__ import annotations

import ast
import hashlib
import importlib.metadata
import json
import logging
import os
import stat
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass, field
from pathlib import Path, PureWindowsPath
from typing import TYPE_CHECKING, Any

from . import (
    atomic_write,
    bench_values,
    bundle_signature,
    config_manager,
    equipment_settings,
    file_cache,
    paths,
    project_bundle,
    python_ast,
    run_record,
    test_format,
)
from .evidence_store import FUNCTIONS, RESULT_FILE
from .file_cache import FileCache
from .paths import plain_file
from .project_bundle import BundleUsed, bundle_used, used_of

if TYPE_CHECKING:
    from .run_choice import ToRun

log = logging.getLogger(__name__)

_APP_DIST_NAME = "procedo-bench"


#: The name the copy of a test's ``test.py`` that runs has in its run folder.
SCRIPT_COPY = "test.py"
#: The files a run's save writes itself: never one of its attachments, never kept over.
SAVE_OWN = frozenset({RESULT_FILE, "interactive_log.jsonl"})
#: The folder of a run that holds the documents its draft ran with, and their role in its
#: manifest.
DEFINITION = "definition"
#: The key a run's bundle ref gains when its bundle did not match its signature (:func:`signed`).
MODIFIED = "modified"
#: Why Bench does not run a test that has no id (:func:`test_id_of`).
NO_TEST_ID = (
    "This test can't be run: its test.json can't be read. Open it in Studio and save it again."
)


@dataclass(frozen=True)
class RunProvenance:
    test: str
    #: {"id", "version"} (+ ``"modified": True``, :func:`signed`), or None with no active bundle
    bundle: dict | None
    definition_sha256: str  # "" without an executable definition
    app_version: str  # "" when the package carries no installed metadata
    python_packages: tuple = ()  # the bundle's, recorded with the run's functions
    attachments: str = run_record.SEPARATE  # the project's, how the run keeps its files
    #: The bench values the run ran with, ``{constant: value}`` (``bench_values.used``): which
    #: address each instrument was measured on, remote or manual.
    bench_values: dict = field(default_factory=dict)
    #: The test's release the run ran (``test_version``), or the one its draft comes from;
    #: None: a draft of a test never released.
    test_version: int | None = None
    #: The run ran a draft: the files are not release ``test_version``'s.
    test_version_edited: bool = False
    #: The documents a run keeps with it (``test_release.documents`` as read at its start), by
    #: their names: a draft's; ``{}`` when a release file holds them (``State.held``).
    documents: dict = field(default_factory=dict, repr=False)
    #: The test's hidden id (``test_format.TEST_ID``) as its ``test.json`` held it when the run
    #: was read; "" when it held none.
    test_id: str = ""


@dataclass(frozen=True)
class RunStart:
    """What a test runs, read once at its start: its files' bytes, by their names in the run folder
    (``test.py`` and the ``functions/…`` it runs; a code test's ``openhtf/…`` and
    ``functions/…``), the one that runs (``entry``),
    and the provenance taken from them."""

    files: dict[str, bytes]
    entry: str
    provenance: RunProvenance
    #: A code test's instruments, the row each plug is given: ``{id: row}`` (none for a text test).
    rows: dict = field(default_factory=dict)

    @property
    def source(self) -> str:
        return self.files[self.entry].decode("utf-8")


def text_digest(
    procedure: bytes,
    script: bytes | None,
    functions: dict[str, bytes],
    equipment: bytes | None = None,
) -> str:
    """Hash the procedure, generated script, optional equipment settings and function files."""
    h = hashlib.sha256()
    h.update(procedure)
    if script is None:
        h.update(b"\0guided-without-script\0")
    else:
        h.update(script)
    if equipment is not None:
        _hash_files(h, {equipment_settings.FILE: equipment})
    _hash_files(h, functions)
    return h.hexdigest()


def text_definition_digest(docs: dict[str, bytes], *, guided: bool = False) -> str:
    """Hash the chosen text-test documents. Guided can run without generated Python."""
    procedure, script = docs.get("procedure.json"), docs.get("test.py")
    if procedure is None or (script is None and not guided):
        return ""
    return text_digest(procedure, script, functions_in(docs), docs.get(equipment_settings.FILE))


def code_digest(files: dict[str, bytes]) -> str:
    """sha256 over a code test's files, each its name and its bytes, by name."""
    h = hashlib.sha256()
    _hash_files(h, files)
    return h.hexdigest()


def _hash_files(h, files: dict[str, bytes]) -> None:
    for name in sorted(files):
        h.update(f"{name}\0{len(files[name])}\0".encode())
        h.update(files[name])


def functions_in(docs: dict[str, bytes]) -> dict[str, bytes]:
    """The ``functions/`` files among a test's documents *docs*, by their names."""
    return {name: data for name, data in docs.items() if name.split("/", 1)[0] == FUNCTIONS}


def code_files(project_root: Path, test: str, read: Reading) -> dict[str, Path]:
    """A code test's files by their names in its run folder: every file of ``tests/<test>/openhtf/``
    (``openhtf/test.py``, ``openhtf/helpers.py``…), then each ``functions/`` file they import, also
    through another one (``functions/power_phases.py``), read with ``ast`` and never run; never a
    link, a dot-name or ``__pycache__``; its shared ``equipment.json`` when it has one. ``{}``
    without ``openhtf/test.py``. *read*: the reading the files read and looked at on the way are
    kept in (:class:`Reading`)."""
    root = Path(project_root)
    code = root / "tests" / test / test_format.CODE_DIR
    if not read.is_file(code / "test.py"):
        return {}
    found = {f"{test_format.CODE_DIR}/{rel}": path for rel, path in read.tree(code)}
    settings = code.parent / equipment_settings.FILE
    shared = {equipment_settings.FILE: settings} if read.is_file(settings) else {}
    return {**found, **functions_imported(root, list(found.values()), read), **shared}


def code_documents(project_root: Path, test: str, read: Reading | None = None) -> dict[str, bytes]:
    """A code test's :func:`code_files`, each read once, by their names in its run folder. An
    unreadable file raises OSError. *read*: the reading they are taken from (one holding files
    just written gives them without reading them back); None: a new one."""
    read = Reading() if read is None else read
    found = code_files(project_root, test, read)
    return {name: read.read(path) for name, path in found.items()}


def text_documents(
    project_root: Path,
    test_dir: Path,
    names: tuple[str, ...] = ("procedure.json", "test.py", equipment_settings.FILE),
    read: Reading | None = None,
) -> dict[str, bytes]:
    """The documents *names* of the text test in *test_dir* that are there, then the
    ``functions/`` files they run (:func:`text_functions`), by their names in a run folder; each
    file read once, never stat'ed first (on a share each is a round trip). An unreadable file
    raises OSError. *read*: as :func:`code_documents` takes it."""
    read = Reading() if read is None else read
    docs = {}
    for name in names:
        try:
            docs[name] = read.read(test_dir / name)
        except FileNotFoundError:  # not there
            continue
    functions = text_functions(project_root, test_dir, docs, read)
    return {**docs, **{name: read.read(path) for name, path in functions.items()}}


def text_functions(
    project_root: Path,
    test_dir: Path,
    docs: dict[str, bytes],
    read: Reading,
) -> dict[str, Path]:
    """The ``functions/`` files the text test in *test_dir* runs, by their names in a run folder:
    those its ``test.py`` imports and those the ``Call`` steps of its ``procedure.json`` name,
    each with what it imports (:func:`functions_imported`, :func:`functions_called`) — *docs*: its
    documents' bytes, by their names (those it has), read through *read*: the reading the files
    read and looked at on the way are kept in (:class:`Reading`)."""
    found = {}
    if "test.py" in docs:
        found = functions_imported(project_root, [Path(test_dir) / "test.py"], read)
    if "procedure.json" in docs:
        found.update(functions_called(project_root, docs["procedure.json"], read))
    return found


@dataclass
class Reading:
    """One reading of a test's files (its documents, the ``functions/`` files they run): each
    file read once (:meth:`read`), looked at once (:meth:`is_file`, :meth:`is_dir`) and each
    folder listed once (:meth:`tree`) — on a share each is a round trip; a file found missing is
    not tried again. Kept for that reading only: the next one reads them again. It may start
    holding files just written (their bytes, by their paths: ``test_release.state``'s
    *written*): those are never read nor looked at again, as files, never links."""

    data: dict[Path, bytes] = field(default_factory=dict)
    there: dict[Path, bool] = field(default_factory=dict)
    folders: dict[Path, bool] = field(default_factory=dict)
    missing: set[Path] = field(default_factory=set)
    trees: dict[Path, list[tuple[str, Path]]] = field(default_factory=dict)
    jsons: dict[bytes, Any] = field(default_factory=dict)

    def read(self, path: Path) -> bytes:
        """*path*'s bytes, read the first time they are asked. OSError when it cannot be read
        (FileNotFoundError, again without a look, for one found missing)."""
        if path in self.missing:
            raise file_cache.not_found(path)
        if path not in self.data:
            try:
                self.data[path] = path.read_bytes()
            except FileNotFoundError:
                self.missing.add(path)
                raise
        return self.data[path]

    def parsed(self, data: bytes) -> Any:
        """*data* (a ``procedure.json``'s bytes) parsed the first time it is asked, ValueError
        when it does not parse: one object, shared, so no reader changes it."""
        if data not in self.jsons:
            self.jsons[data] = json.loads(data.decode("utf-8-sig"))
        return self.jsons[data]

    def is_file(self, path: Path) -> bool:
        """Whether *path* is a file, a file read already being one, one found missing not."""
        if path in self.missing:
            return False
        return path in self.data or self._look(self.there, path, Path.is_file)

    def tree(self, folder: Path) -> list[tuple[str, Path]]:
        """:func:`tree_files` of *folder*, listed the first time it is asked."""
        if folder not in self.trees:
            self.trees[folder] = tree_files(folder, files=self.data)
        return self.trees[folder]

    def files(self) -> FileCache:
        """A cache answering what this reading read, and found missing, without the disk
        (``file_cache.held``); any other file is read from disk."""
        return file_cache.held(self.data, self.missing)

    def is_dir(self, path: Path) -> bool:
        """Whether *path* is a folder."""
        return self._look(self.folders, path, Path.is_dir)

    @staticmethod
    def _look(known: dict[Path, bool], path: Path, ask: Callable[[Path], bool]) -> bool:
        """*ask*(*path*), asked the first time only (*known*: the answers so far)."""
        if path not in known:
            known[path] = ask(path)
        return known[path]


def functions_imported(project_root: Path, sources: list[Path], read: Reading) -> dict[str, Path]:
    """The ``functions/`` files the Python files of *sources* import, also through another one,
    by their names in a run folder (``functions/power_phases.py``); read with ``ast``, never
    run. *read*: the reading the files read and looked at on the way are kept in
    (:class:`Reading`)."""
    functions = Path(project_root) / FUNCTIONS
    found: dict[str, Path] = {}
    todo = [path for path in sources if path.suffix == ".py"]
    while todo:
        for path in _imported(todo.pop(), functions, read):
            name = _run_name(functions, path)
            if name not in found:
                found[name] = path
                todo.append(path)
    return found


def functions_called(project_root: Path, procedure: bytes, read: Reading) -> dict[str, Path]:
    """The ``functions/`` files the ``Call`` steps of a text test's ``procedure.json`` (its bytes)
    name, those in blocks (``@FOR``, ``@IF``) too, by their names in a run folder —
    ``power.power_up``: ``functions/power.py``; ``dsp.filters.lowpass``:
    ``functions/dsp/filters.py``, ``dsp/__init__.py`` too —, then what they import
    (:func:`functions_imported`). A Call is made by name at run time, so no import says it.
    None when the file does not parse (its run says why it cannot load). *read*: the reading the
    files read and looked at on the way are kept in (:class:`Reading`)."""
    try:
        parsed = read.parsed(procedure)
    except ValueError:  # UnicodeDecodeError too
        return {}
    steps = parsed.get("steps") if isinstance(parsed, dict) else None
    functions = Path(project_root) / FUNCTIONS
    modules = [f.split(".")[:-1] for f in _called(steps if isinstance(steps, list) else [])]
    found = _modules_files(functions, modules, read)
    called = {_run_name(functions, path): path for path in found}
    return {**called, **functions_imported(project_root, list(called.values()), read)}


def _called(nodes: list) -> list[str]:
    """The function names of the Call steps of a step list, those in blocks included (the
    engine's ``function_catalog._calls`` walk)."""
    out = []
    for node in nodes:
        if not isinstance(node, dict):
            continue
        if node.get("op") == "call" and isinstance(node.get("function"), str):
            out.append(node["function"])
        for value in node.values():
            if isinstance(value, list):
                out += _called(value)
    return out


def _run_name(functions: Path, path: Path) -> str:
    """The name in a run folder of *path*, a file of the project's *functions* folder."""
    return f"{FUNCTIONS}/{path.relative_to(functions).as_posix()}"


def tree_files(
    folder: Path,
    onerror: Callable[[OSError], None] | None = None,
    files: Collection[Path] = (),
) -> list[tuple[str, Path]]:
    """Every file under *folder* by its path under it, never through a link, a dot-name or
    ``__pycache__``. ``onerror``: called with a folder's listing error (``os.walk``'s; by
    default that folder is skipped). *files*: paths known to be files (just written in place),
    not asked whether they are links."""
    out = []
    for at, dirs, names in os.walk(folder, onerror=onerror):
        dirs[:] = [d for d in dirs if _kept(Path(at, d))]
        out += [
            (Path(at, n).relative_to(folder).as_posix(), Path(at, n))
            for n in names
            if _kept(Path(at, n), files)
        ]
    return sorted(out)


def _kept(path: Path, files: Collection[Path] = ()) -> bool:
    """Not a dot-name, ``__pycache__`` or a link — one of *files* (a reading's: just written in
    place, or kept already) is not asked again whether it is a link."""
    return not (
        path.name.startswith(".")
        or path.name == "__pycache__"
        or (path not in files and paths.is_link(path))
    )


def _imported(source: Path, functions: Path, read: Reading) -> list[Path]:
    """The ``functions/`` files *source* imports (``import power_phases``, ``from dsp.filters import
    x``: ``dsp/__init__.py`` too; a ``functions/`` file's relative ``from . import calibration``
    too, read against its package); none when it does not parse (its run says why it cannot
    load). Read with ``ast`` in a child process (:mod:`.python_ast`): a 200-step test.py parsed
    here held the GIL ~90 ms on the worker that reads a test's release state after each save,
    and the window stalled. *read*: the reading it is part of (:class:`Reading`)."""
    modules: list[list[str]] = []
    for node in python_ast.imports(read.read(source)) or ():
        if isinstance(node, ast.Import):
            modules += [alias.name.split(".") for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            base = _import_base(source, functions, node)
            if base is None:
                continue
            modules.append(base)
            modules += [[*base, alias.name] for alias in node.names if alias.name != "*"]
    return _modules_files(functions, modules, read)


def _import_base(source: Path, functions: Path, node: ast.ImportFrom) -> list[str] | None:
    """The module a ``from … import`` of *source* imports from, as parts (``from .dsp import x``
    in ``functions/power.py``'s package…); None when it names none in *functions*: a relative
    import outside it, or past its top package."""
    named = node.module.split(".") if node.module else []
    if node.level == 0:
        return named or None
    try:  # a module's package is its folder, as is a package's (its __init__.py)
        package = list(source.parent.relative_to(functions).parts)
    except ValueError:
        return None
    if node.level - 1 >= len(package):  # a top-level module has no package to be relative to
        return None
    return [*package[: len(package) - (node.level - 1)], *named]


def _modules_files(functions: Path, modules: list[list[str]], read: Reading) -> list[Path]:
    """The files of the modules *modules* (each as parts, ``["dsp", "filters"]``) in
    *functions*: each package's ``__init__.py`` on its way and the module's own ``.py``, those
    that are there, each looked at once (*read*: ``from rules_packager_base import a, b, c``
    names the same package for each name it imports), never under a folder that is not there
    (``from rules_packager_base.test_helpers import x`` imports the bundle's package: there is no
    ``functions/rules_packager_base/``). None for a name that is no dotted Python name (a Call's
    comes from a file anyone may edit)."""
    found = dict.fromkeys(p for parts in modules for p in _candidates(functions, parts, read))
    return [p for p in found if read.is_file(p) and _kept(p, read.data)]


def _candidates(functions: Path, parts: list[str], read: Reading) -> list[Path]:
    """Where the files of the module *parts* would be in *functions* (:func:`_modules_files`),
    in the folders that are there."""
    if not parts or not all(part.isidentifier() for part in parts):
        return []
    out = []
    for k in range(1, len(parts) + 1):
        base = functions.joinpath(*parts[:k])
        if not read.is_dir(base.parent):
            break
        out.append(base.with_suffix(".py"))
        if read.is_dir(base):
            out.append(base / "__init__.py")
    return out


def definition_sha256(project_root: Path, test: str) -> str:
    """Hash the documents in the test's folder, including its shared equipment settings.

    A text test with settings can have a guided definition before its script is generated.
    A code test needs ``openhtf/test.py``.
    """
    test_dir = project_root / "tests" / test
    if test_format.active_format(test_dir) == test_format.CODE:
        files = code_documents(project_root, test)
        return code_digest(files) if files else ""
    docs = text_documents(project_root, test_dir)
    return text_definition_digest(docs, guided=equipment_settings.FILE in docs)


def signed(ref: dict | None, modified: bool | None) -> dict | None:
    """The bundle *ref* a run records, with ``"modified": true`` when its bundle did not match
    its signature (*modified*, ``bundle_signature``); as it is otherwise — absent, never false."""
    return {**ref, MODIFIED: True} if ref and modified else ref


def read_start(
    project_root: Path, test: str, script: Path, bundle: BundleUsed, chosen: ToRun | None = None
) -> RunStart:
    """``script`` (the test's ``test.py``) and ``procedure.json``, each read once, now, with
    the provenance of a run of them on *bundle* and how the project keeps a run's files: the
    bytes its documents were read with (:func:`_documents_now`). *chosen* (``run_choice``): the
    documents to run, read already — a release's run instead of the test's files, its
    ``functions/`` files with it. The ``functions/`` files read with the documents are among the
    start's files: what runs of them is what was fingerprinted. An unreadable file raises
    OSError."""
    from . import bench_inventory

    chosen, version, kept = _documents_now(project_root, test, chosen)
    docs = chosen.documents
    folder = Path(project_root) / "tests" / test
    functions = functions_in(docs)  # what it imports and Calls, read with the rest
    release = chosen.release is not None
    if release:  # nothing of the test's folder runs
        if "test.py" not in docs:
            raise FileNotFoundError(f"release v{chosen.release} of {test} holds no test.py")
        data, proc = docs["test.py"], docs.get("procedure.json")
    else:
        data = _read_once(docs, "test.py", Path(script), folder)
        proc = _read_once(docs, "procedure.json", folder / "procedure.json", folder)
    settings = bench_inventory.settings_from_documents(docs)
    definition = (
        text_digest(proc, data, functions, docs.get(equipment_settings.FILE))
        if proc is not None
        else ""
    )
    if settings is not None:
        runs, bench = _structured_bench_copy(project_root, folder, data, proc, settings)
    else:
        runs, bench = _bench_copy(Path(script), data)
    return RunStart(
        # its functions/ files as read here are written into the run, over the runner's snapshot
        # of today's folder: one saved since never runs under this fingerprint and release
        # label (a release's are the only ones its run holds)
        {SCRIPT_COPY: runs, **functions},
        SCRIPT_COPY,
        _provenance(project_root, test, bundle, definition, bench, version, kept, chosen.test_id),
    )


def test_id_of(project_root: Path, test: str) -> str:
    """The hidden id of *test* (``tests/<test>``), read from its ``test.json`` now; "" when it
    holds none (``test_format.read_test``)."""
    return test_format.read_test(Path(project_root) / "tests" / test)[2]


def _read_once(docs: dict[str, bytes], name: str, path: Path, folder: Path) -> bytes | None:
    """*path*'s bytes: the documents' *name* when it is that file of the test's *folder*, else
    read now (None when it is not there and the documents have none)."""
    if name in docs and path == folder / name:
        return docs[name]
    return path.read_bytes() if name == "test.py" or path.is_file() else None


def read_code_start(
    project_root: Path, test: str, bundle: BundleUsed, chosen: ToRun | None = None
) -> RunStart:
    """A code test's :func:`code_files`, each read once, now, with the provenance of a run of them
    on *bundle*; *chosen* (``run_choice``): its files read already — a release's, for a run of
    one. An unreadable file, or no ``openhtf/test.py``, raises OSError. Its instruments: this PC's
    rows for those files (``bench_inventory``); ``run_choice.CannotRun`` saying why when they cannot
    be read (it does not load, a bad ``equipment.json``…): it never runs without them."""
    from . import bench_inventory, run_choice, test_release  # they import this module

    test_id = None if chosen is None else chosen.test_id
    files = code_documents(project_root, test) if chosen is None else dict(chosen.documents)
    if test_format.CODE_SCRIPT not in files:
        raise FileNotFoundError(f"tests/{test}/{test_format.CODE_SCRIPT} is missing")
    # its state read from the bytes that run, against the releases *chosen* was read with
    releases = None if chosen is None else chosen.releases
    if releases is None and test_id is not None:
        releases = test_release.releases_by_id(project_root, test_id)
    now = test_release.state_of(Path(project_root), test, test_format.CODE, files, releases)
    kept, definition = ({} if now.held else dict(files)), code_digest(files)
    try:
        rows = bench_inventory.for_code_documents(project_root, test, files)
    except OSError as exc:  # its start says why, never "has no instrument" from the run
        raise run_choice.CannotRun(f"its instruments could not be read: {exc}") from exc
    bench = bench_inventory.constants(rows, project_root=project_root, local_only=True, code=True)
    return RunStart(
        files,
        test_format.CODE_SCRIPT,
        _provenance(project_root, test, bundle, definition, bench, now.run_fields, kept, test_id),
        rows,
    )


def _bench_copy(script: Path, data: bytes) -> tuple[bytes, dict]:
    """The bytes of the test's script that run on this PC — *data* (the project's) with this
    PC's bench values written in — and the bench values they hold. A script that is no UTF-8
    text has none any reader sees: it runs as it is."""
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return data, {}
    runs = bench_values.effective_source(script, text)
    used = bench_values.used(runs, bench_values.device_context(script, runs))
    return (data if runs == text else runs.encode("utf-8")), used


def _structured_bench_copy(
    project_root: Path,
    test_dir: Path,
    data: bytes,
    procedure: bytes | None,
    settings: dict,
) -> tuple[bytes, dict]:
    """Apply the resolved inventory of the selected definition to its generated code."""
    from . import bench_inventory, pack_extractors

    doc = pack_extractors.procedure_from_bytes(procedure)
    if not isinstance(doc, dict):
        raise OSError("the procedure could not be read for the equipment settings")
    source = data.decode("utf-8")
    rows = bench_inventory.for_documents(
        project_root,
        test_dir,
        doc,
        settings,
        procedure_sha256=bench_inventory.generated_sha256(source),
    )
    constants = bench_inventory.constants(rows, project_root=project_root)
    bench_inventory.verify_rendered(project_root, source, rows)
    result = bench_values.apply_constants(source, constants, strict=True)
    bench = bench_inventory.constants(rows, local_only=True, project_root=project_root)
    return result.encode("utf-8"), bench


def _provenance(
    project_root: Path,
    test: str,
    bundle: BundleUsed,
    definition: str,
    bench: dict,
    version: tuple[int | None, bool],
    kept: dict[str, bytes],
    test_id: str | None,
) -> RunProvenance:
    """A run of *test* starting now on *bundle*: its definition's hash, how the project keeps
    a run's files, the bench values it runs with, the test's release *version* read with them
    (``(test_version, test_version_edited)``), the documents it keeps (*kept*) and the test's
    hidden id *test_id* read with them (None: read now, :func:`test_id_of`)."""
    return RunProvenance(
        test,
        bundle.ref,
        definition,
        app_version(),
        bundle.python_packages,
        config_manager.read_attachments(project_root / "config"),
        bench,
        *version,
        kept,
        test_id_of(project_root, test) if test_id is None else test_id,
    )


def _documents_now(
    project_root: Path, test: str, chosen: ToRun | None = None
) -> tuple[ToRun, tuple[int | None, bool], dict[str, bytes]]:
    """What a run of *test* runs — *chosen* (read already), else its files read once, now
    (``run_choice.files``, with its id) —, the release fields a run of them records
    (``(test_version, test_version_edited)``, ``State.run_fields``: against the releases
    *chosen* was read with, else read now) and the documents it keeps: every one for a draft,
    none when a release file holds them. An unreadable file raises OSError."""
    from . import run_choice, test_release  # they import this module

    root = Path(project_root)
    if chosen is None:
        chosen = run_choice.files(root, test)
    releases = chosen.releases
    if releases is None and chosen.test_id is not None:
        releases = test_release.releases_by_id(root, chosen.test_id)
    now = test_release.state_of(root, test, chosen.fmt, chosen.documents, releases)
    return chosen, now.run_fields, ({} if now.held else chosen.documents)


def keep_documents(run_dir: Path, prov: RunProvenance) -> None:
    """The documents *prov* keeps, written into the run as ``definition/<name>`` before it is
    hashed: what a run of a draft ran with, since drafts are not kept. A project that keeps a
    run in one file keeps them inside its record instead (:func:`results_fields`). One that
    cannot be written is logged: the run is saved without it, never lost for it."""
    if prov.attachments == run_record.SINGLE:
        return
    for name, data in prov.documents.items():
        path = Path(run_dir, DEFINITION, *name.split("/"))
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        except OSError as exc:
            log.warning("%s of %s is not kept with its run: %s", name, prov.test, exc)


def role(name: str) -> str:
    """The role a run's file *name* has in its manifest: ``definition`` for the documents its
    draft ran with (:func:`keep_documents`); ``""`` for any other."""
    return DEFINITION if name.split("/", 1)[0] == DEFINITION else ""


class BadRunName(ValueError):
    """A file name that is no file inside a run's folder (:func:`run_file`)."""


def run_file(run_dir: Path, name: str, folder: str = "") -> Path:
    """Where the file *name* (``functions/dsp/filters.py``: ``/``-separated, relative) goes in
    *run_dir* — under *run_dir*/*folder* when *folder* is given. A name with a backslash, a
    drive or a colon, absolute, with an empty, ``.`` or ``..`` part, or reaching outside that
    folder once resolved (a link on its way) raises :class:`BadRunName`: a release's names come
    from a file anyone may edit, and Windows reads ``..\\x`` or ``C:x`` as a way out."""
    parts = name.split("/")
    bad = (
        not name
        or any(c in name for c in "\\:\0")
        or PureWindowsPath(name).anchor
        or any(part in ("", ".", "..") for part in parts)
        or (folder and (parts[0] != folder or len(parts) < 2))
    )
    refused = BadRunName(f"{name!r} is no file of a run's {folder or 'folder'}")
    if bad:
        raise refused
    root = Path(run_dir).resolve()
    path = root.joinpath(*parts).resolve()
    if not path.is_relative_to(root / folder if folder else root) or path == root / folder:
        raise refused
    return path


def write_run_file(run_dir: Path, name: str, data: bytes, folder: str = "") -> None:
    """*data* written as the run's file *name* (:func:`run_file`), all or nothing, over a file
    already there even when it is read-only. A bad name raises :class:`BadRunName`, a failed
    write OSError: what runs is never left half-written or someone else's."""
    path = run_file(run_dir, name, folder)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_file() and not os.access(path, os.W_OK):
        os.chmod(path, path.stat().st_mode | stat.S_IWRITE)
    atomic_write.write_bytes(path, data)


def write_copy(run_dir: Path, start: RunStart) -> Path:
    """The copy of *start*'s files that runs, in the run's own folder; the one that runs. A name
    that is no file of the run raises :class:`BadRunName`, a file that cannot be written OSError
    (:func:`write_run_file`): the run does not start."""
    for name, data in start.files.items():
        write_run_file(run_dir, name, data)
    return Path(run_dir, start.entry)


def remove_copy(run_dir: Path, start: RunStart) -> None:
    """Take the copy of *start*'s test files out of a run before it is saved, the folders it
    made with them once empty: the evidence holds their hash. The ``functions/`` files stay, as
    a text test's functions snapshot does (the run records each one's hash)."""
    folders = set()
    for name in start.files:
        if name.split("/")[0] != FUNCTIONS:
            Path(run_dir, name).unlink(missing_ok=True)
            folders.update(Path(run_dir, name).parents)
    for folder in sorted(
        folders - set(Path(run_dir).parents) - {Path(run_dir)}, key=lambda f: -len(f.parts)
    ):
        if folder.is_dir() and not any(folder.iterdir()):
            folder.rmdir()


def app_version() -> str:
    """This package's installed version, or ``""`` without distribution metadata
    (an unpackaged checkout)."""
    try:
        return importlib.metadata.version(_APP_DIST_NAME)
    except importlib.metadata.PackageNotFoundError:
        return ""


def for_run(
    project_root: Path | None,
    test: str,
    chosen: ToRun | None = None,
    known_bundle: Any = project_bundle.UNREAD,
    files: FileCache | None = None,
    config: dict | None = None,
    *,
    bench_snapshot: dict | None = None,
) -> RunProvenance:
    """What a run of ``test`` is produced by, right now — for a run saved with no
    :func:`read_start` behind it (a guided run's, read off the GUI thread as it opens); *chosen*
    (``run_choice``): the documents it runs, read already with the test's id (a release's for a
    run of one), else the test's files read now. Its
    bundle is checked against its signature (:func:`signed`): it may hash the bundle, so never
    on a GUI thread. ``project_root=None`` (a store with no
    project, e.g. today's FTPS backend) carries no bundle, no definition hash and no test id;
    the app version is independent of the project and is always attempted. *known_bundle*:
    the project's bundle when the caller read it already (None: it has none). *files*: the
    caller's reading (``file_cache``) a release's run reads the test's script through
    (:func:`_bench_values`); *config*: the project's ``config.json`` as the caller read it (None:
    read now). *bench_snapshot*: the effective bench values already resolved for a guided
    run, including an empty bench. Its procedure can run without a generated script.

    Never fails the commit it is part of: a project folder that cannot be read at
    this moment (a share that flickers) leaves the bundle and the definition hash
    out, as for no project, and says so in the log."""
    bundle, definition, attachments = BundleUsed(None), "", run_record.SEPARATE
    bench: dict = {}
    version: tuple[int | None, bool] = (None, False)
    kept: dict[str, bytes] = {}
    test_id: str | None = ""
    if project_root:
        test_id = None if chosen is None else chosen.test_id
        try:
            bundle = (
                bundle_used(project_bundle.project_bundle_path(project_root))
                if known_bundle is project_bundle.UNREAD
                else used_of(known_bundle)
            )
            modified = bundle_signature.modified(Path(project_root))
            bundle = BundleUsed(signed(bundle.ref, modified), bundle.python_packages)
            chosen, version, kept = _documents_now(project_root, test, chosen)
            test_id = chosen.test_id
            definition, bench = _guided_definition(
                project_root, test, chosen, files, bench_snapshot
            )
        except OSError as exc:
            log.warning(
                "Provenance of %s not recorded, the project folder did not answer: %s", test, exc
            )
            bundle, definition, bench, version, kept = BundleUsed(None), "", {}, (None, False), {}
        if test_id is None:  # not read with its files
            test_id = test_id_of(project_root, test)
        if config is None:
            attachments = config_manager.read_attachments(Path(project_root) / "config")
        else:
            attachments = config_manager.attachments_in(config)
    return RunProvenance(
        test,
        bundle.ref,
        definition,
        app_version(),
        bundle.python_packages,
        attachments,
        bench,
        *version,
        kept,
        test_id,
    )


def _guided_definition(
    root: Path, test: str, chosen: ToRun, files: FileCache | None, snapshot: dict | None
) -> tuple[str, dict]:
    from . import bench_inventory, pack_extractors

    folder = Path(root) / "tests" / test
    if chosen.fmt != test_format.CODE:
        settings = bench_inventory.settings_from_documents(chosen.documents)
        if snapshot is not None:
            return text_definition_digest(chosen.documents, guided=True), dict(snapshot)
        if settings is not None:
            document = pack_extractors.procedure_from_bytes(chosen.documents.get("procedure.json"))
            if document is None:
                raise OSError("the procedure could not be read for the equipment settings")
            rows = bench_inventory.for_documents(root, folder, document, settings)
            bench = bench_inventory.constants(rows, project_root=root, local_only=True)
            return text_definition_digest(chosen.documents, guided=True), bench
    return _fingerprint(chosen), _bench_values(folder, chosen, files)


def _bench_values(test_dir: Path, chosen: ToRun, files: FileCache | None) -> dict:
    """The bench values a run of *chosen* runs with on this PC: those of the test's script, this
    PC's values written in — as *chosen* read it with the test's files; for a release's run, the
    test's script of the release's format, read now through *files* ({} without one)."""
    name = test_format.CODE_SCRIPT if chosen.fmt == test_format.CODE else "test.py"
    script = test_dir / name
    if chosen.release is None:
        data = chosen.documents.get(name)
        return {} if data is None else _bench_copy(script, data)[1]
    text = bench_values.read_text(script, files) if file_cache.exists(script, files) else None
    return (
        {} if text is None else bench_values.used(text, bench_values.device_context(script, text))
    )


def _fingerprint(chosen: ToRun) -> str:
    """What *chosen* runs, hashed as :func:`definition_sha256` hashes the test's files."""
    from . import test_release  # it imports this module

    return test_release.fingerprint_of(chosen.fmt, chosen.documents)


def results_fields(prov: RunProvenance, operator: str = "") -> dict:
    """What the run's ``results.json`` keeps of ``prov`` (its ``metadata.procedo``): the test's
    hidden id (``test_id``), ``bundle`` (``{"id", "version"}``), ``definition_sha256``, the
    ``test_version`` and
    ``test_version_edited`` (true only), ``app_version``, the ``operator`` and the
    ``bench_values`` it ran with (``{constant: value}``), each only when known — the manifest's
    values, so the result file alone says what produced it, and on which addresses (the bundle's
    ``modified`` with it, :func:`signed`). A project
    that keeps a run in one file also keeps there the documents a draft ran with
    (``definition``: ``{name: text}``, ``{"base64": …}`` for one that is no UTF-8 text)."""
    from . import test_release  # it imports this module

    inside = prov.documents if prov.attachments == run_record.SINGLE else {}
    fields = (
        ("test_id", prov.test_id),
        ("bundle", prov.bundle),
        ("definition_sha256", prov.definition_sha256),
        ("test_version", prov.test_version),
        ("test_version_edited", prov.test_version_edited),
        ("app_version", prov.app_version),
        ("operator", operator),
        ("bench_values", prov.bench_values),
        (DEFINITION, {name: test_release.encoded(data) for name, data in inside.items()}),
    )
    return {k: v for k, v in fields if v}


#: What produced a run, as its manifest and its record's ``metadata.procedo`` both keep it.
MADE = ("test_id", "bundle", "definition_sha256", "test_version", "test_version_edited")
#: A run's version that is not the test's version now, and one whose bytes are not its number's.
OLDER = "older version"
EDITED = "edited"


def made(manifest: dict | None, record: object) -> dict:
    """The :data:`MADE` fields of a run, its record's (``metadata.procedo``) over its manifest's:
    an older run recorded them in its manifest alone."""
    found = {k: v for k, v in (manifest or {}).items() if k in MADE}
    if isinstance(record, dict):
        found.update((k, v) for k, v in run_record.procedo(record).items() if k in MADE)
    return found


def _number(fields: dict) -> int | None:
    number = fields.get("test_version")
    return number if type(number) is int and number >= 1 else None


def version_flags(fields: dict, current: int | None) -> list[str]:
    """Why a run's version needs a word: :data:`EDITED` (the bytes that ran are not that
    release's: a draft from it), :data:`OLDER` (the test is at a later number *current* now)."""
    number = _number(fields)
    if number is None:
        return []
    flags = [EDITED] if fields.get("test_version_edited") else []
    if current is not None and number < current:
        flags.append(OLDER)
    return flags


def report_fields(result: dict | None, current: int | None = None) -> dict[str, str | bool]:
    """What a run's record (``metadata.procedo``) recorded, as the report template's per-test
    keys (``bundle_name``, ``bundle_version``, ``bundle_modified`` — true when the run's bundle
    did not match its signature, :func:`signed` —, ``procedure_fingerprint`` — the first 8
    characters of ``procedure_fingerprint_full``, the definition's sha256 —, ``test_version``,
    the test's version number, and ``test_version_note``, ``older version`` and/or ``edited``
    with *current* the test's number now); each ``""`` (``bundle_modified`` false) for a run that
    recorded none of it (OpenHTF's own JSON, a test with no result)."""
    found = run_record.procedo(result or {})
    bundle = found.get("bundle") or {}
    digest = found.get("definition_sha256") or ""
    return {
        "bundle_name": bundle.get("id", ""),
        "bundle_version": bundle.get("version", ""),
        "bundle_modified": bundle.get(MODIFIED) is True,
        "procedure_fingerprint": digest[:8],
        "procedure_fingerprint_full": digest,
        "test_version": str(found.get("test_version") or ""),
        "test_version_note": ", ".join(version_flags(found, current)),
    }


def record_in_results(
    run_dir: Path,
    what: str,
    fields: Callable[[], dict],
    header: dict | None = None,
    inline: Collection[str] = (),
    sha1: Mapping[str, str] | None = None,
) -> bytes | None:
    """Adds ``fields()`` to the ``metadata.procedo`` of ``<run_dir>/results.json`` and ``header``
    (OpenHTF's own run keys: ``dut_id``, ``station_id``) to the record, gives each attachment
    whose file *sha1* names (``{file: sha1}``, its PNG pictures as stored) that ``sha1``
    (``run_record.with_sha1``), and puts each of its attachments whose file is one of ``inline``
    (the run's files, by their ``/`` path in it) inside it (``run_record.inlined``), that file
    then removed — the one rewrite of a result file after its run. Nothing without that file or
    with nothing to add; a results file (or a field, or a file to put inside) that cannot be read
    or written is logged as ``what`` not recorded and left as it is, its files with it. Returns
    the bytes the result file holds after it when it read the file (the caller's manifest takes
    them instead of reading the file again), else ``None``."""
    run_dir = Path(run_dir)
    results = run_dir / RESULT_FILE
    if not results.is_file():
        return None
    held = None
    embedded: list[str] = []
    try:
        added, header = fields(), {k: v for k, v in (header or {}).items() if v}
        if added or header or inline or sha1:
            held = results.read_bytes()
            data = json.loads(held)
            record = {**(run_record.with_procedo(data, added) if added else data), **header}
            if sha1:
                record = run_record.with_sha1(record, sha1)
            if inline:
                record, embedded = run_record.inlined(
                    record, lambda f: _run_file(run_dir, f) if f in inline else None
                )
            if record != data:  # a record that holds them already is left byte for byte
                held = atomic_write.json_text(record).encode("utf-8")
                atomic_write.write_bytes(results, held)
    except (OSError, ValueError, TypeError, AttributeError) as exc:  # results.json holds no object
        log.warning("%s not recorded in %s: %s", what, results, exc)
        return None
    for name in embedded:  # inside the record now: never kept twice
        path = plain_file(run_dir, name)  # proved again right before the removal
        try:
            if path is not None:
                path.unlink(missing_ok=True)
            elif os.path.lexists(run_dir / name):
                raise OSError("it is no longer a plain file of the run")
        except OSError as exc:
            log.warning("%s is inside %s and stays beside it too: %s", name, results, exc)
    return held


def _run_file(run_dir: Path, name: str) -> bytes | None:
    """The bytes of the run's own file *name* to put inside its record; None (it stays beside
    the record, logged) for one that is no plain file of the run or cannot be read."""
    path = plain_file(run_dir, name)
    try:
        if path is None:
            raise OSError("no plain file of the run (a link, or outside it)")
        return path.read_bytes()
    except (OSError, MemoryError) as exc:
        log.warning("%s of %s stays beside its record: %s", name, run_dir, exc)
        return None


def definition_changed(recorded_sha256: str, project_root: Path, test: str) -> bool:
    """True iff a run recorded with ``recorded_sha256`` no longer matches the
    CURRENT definition of ``test``. False when there is nothing to compare: no
    recorded hash (an older run), or no current definition (the test's files are
    gone) — a reader never warns from a hash it cannot see both sides of."""
    if not recorded_sha256:
        return False
    current = definition_sha256(project_root, test)
    return bool(current) and current != recorded_sha256
