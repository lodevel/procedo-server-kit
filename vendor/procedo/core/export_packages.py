"""Export packages — per-folder export templates, discovered by scanning.

An **export package** is a folder holding a ``schema.json`` manifest (the
report-package schema :mod:`report_schema` validates — ``package_id`` /
``package_version`` / ``template`` / ``fields``, plus the optional ``title``
and ``kind`` keys) beside the template file it names. Two tiers are scanned:
the project's own (``<project>/config/templates/exports/<folder>/``, source
``"project"``), then every switched-on package, through :mod:`package_store`
(its ``exports/`` and ``reports/`` folders; docx/markdown and html), whose
``source`` is the package's name. Nothing is deduplicated: two packages that
offer the same ``package_id`` are both listed, each labelled with its package.
A lookup by id takes the first in discovery order — the project's own, then the
packages in :mod:`package_store` order — which is how a project deliberately
overrides a shipped template, unless it also names where the template comes from
(:func:`source_of`, :func:`first_of`): a default remembers it, so does a report's record.

The project's own are read at each lookup. The packages' are kept in memory once
read (a scan of every package, which each report drawn used to ask again) for what
they were read for (``package_store.places``: the package folders, the packages
switched off, the mark of the last change an app made). Whatever changes the
packages through an app reads them again and leaves a new mark (:func:`read_again`,
on its worker): the Packages window each time it reads the packages (when it opens,
after each change made in it), a template downloaded, added or copied into Local
(:mod:`library_client`, :mod:`package_templates`). The other app, if it runs, reads
the mark in the settings both watch and scans again on a worker the moment its watch
sees it (:func:`_follow_the_other_app`). The GUI thread never scans what it kept:
a lookup there that finds the kept templates stale waits for a worker's scan behind
the common wait. Files changed in ``packages/`` by hand, with no app, are seen once
a Packages window was opened, or after a restart.

``html`` report packages (the results-report template) use the same manifest
and discovery with a second project-tier root, ``config/templates/reports/``
(:func:`project_reports_dir`), and their own default slot.

**Report tools** (``schema.json`` of kind ``"tool"``: a program that writes a report in a format
of its own) are found by the same scan, kept beside the templates, in the packages'
``report_tools/`` folders and a project's ``config/templates/report_tools/``
(:func:`report_tools`). Each is a :class:`ReportTool`, never an :class:`ExportPackage`: no
template lookup returns one, and a template's ``template_path`` is always its template.

A package's identity in a library is ``package_id@package_version`` plus the
content hash of its folder (:mod:`library_entry`), which is what lets the copy
on this PC be compared with the one on the server without trusting either name.

A package may also ship an optional ``extract.py`` beside its ``schema.json`` — a
best-effort inverse of the template for the Word dialog's "Import from
document". It runs as a separate process, from a snapshot of the package
(:func:`prepare_import`, :func:`run_import`), never inside the app.

The project's default package ids are stored under
``origin.default_export_package`` / ``origin.default_report_package`` in
``config/config.json``, where each comes from beside it (``…_source``: :func:`source_of`,
never a path, so the project moved or copied keeps it); :func:`get_default_export_package` and
:func:`get_default_report_package` resolve them with fallbacks so callers
always get a usable package when any is discoverable.
"""

from __future__ import annotations

import json
import logging
import os
import threading
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, ClassVar, TypeVar

from procedo.core import (
    app_settings,
    config_manager,
    library_entry,
    package_run,
    package_store,
    paths,
    report_schema,
)
from procedo.core.process_job import ProcessJob

log = logging.getLogger(__name__)

_DEFAULT_KEY = "default_export_package"
_REPORT_DEFAULT_KEY = "default_report_package"
_WORDING_DEFAULT_KEY = "default_wording_package"  # the wording set (wording_sets)
#: Where the report and export defaults come from (:func:`source_of`), each beside its id. A
#: wording set is named by its id alone: the project's own copy first, deliberately
#: (:mod:`wording_sets`).
_SOURCE = "_source"
_REPORT_SOURCE_KEY = _REPORT_DEFAULT_KEY + _SOURCE
_SOURCE_KEY = _DEFAULT_KEY + _SOURCE
#: Every default of a project, as ``origin`` names it: a configuration template keeps and gives
#: them all (:func:`default_ids_in`).
DEFAULT_KEYS = (
    _REPORT_DEFAULT_KEY,
    _REPORT_SOURCE_KEY,
    _DEFAULT_KEY,
    _SOURCE_KEY,
    _WORDING_DEFAULT_KEY,
)
#: The source of a project's own template (:func:`source_of`): no package may take it as its id.
PROJECT_SOURCE = package_store.PROJECT_ID
BUILTIN_WORD_PACKAGE_ID = "builtin_word_export"
BUILTIN_HTML_PACKAGE_ID = "builtin_html_report"


@dataclass(frozen=True)
class ExportPackage:
    package_id: str
    version: str
    title: str
    kind: str  # "docx" | "markdown" | "html"
    root: Path
    template_path: Path  # root / schema["template"], verified is_file()
    schema: dict
    source: str  # "project", or the name of the package it comes from
    #: The content hash the manifest DECLARES — stamped when the package was
    #: published to a server library, ``""`` for one that never travelled. What
    #: the folder holds right now is ``library_entry.content_sha256``, which is
    #: what any comparison uses: a package edited in place would otherwise be
    #: mistaken for the copy that was published.
    declared_sha256: str = ""
    #: Where package discovery found it: ``"project"``, or its package's place
    #: (:attr:`package_store.Package.place`: ``"builtin"``, ``"local"``, ``"installed"``); ``""``
    #: for a folder loaded outside discovery. Only ``"builtin"`` runs its program unasked
    #: (:mod:`package_trust`).
    origin: str = ""
    #: The id of the package discovery found it in (``procedo``: the built-in one; ``local``);
    #: ``""`` for the project's own and a folder loaded outside discovery.
    package: str = ""


@dataclass(frozen=True)
class ReportTool:
    """One report tool: a program Procedo runs to write a report in a format of its own."""

    kind: ClassVar[str] = report_schema.TOOL
    package_id: str
    version: str
    title: str
    root: Path
    entry: Path  # root / schema["entry"], verified is_file()
    schema: dict
    source: str  # "project", or the name of the package it comes from: what the lists show
    declared_sha256: str = ""
    #: Where package discovery found it, as :attr:`ExportPackage.origin` says; never read off the
    #: name shown (a Local package may be named like a builtin one).
    origin: str = ""
    #: The id of the package discovery found it in, as :attr:`ExportPackage.package` says.
    package: str = ""


# Subdir names, shared with install_helper (single source: the two roots form
# ONE identity namespace, split only by render kind).
LOCAL_EXPORTS_SUBDIR = "exports"
LOCAL_REPORTS_SUBDIR = "reports"
#: Report tools' folder, in a package, in Local and in a project's ``config/templates/``.
REPORT_TOOLS_SUBDIR = library_entry.KINDS[library_entry.REPORT_TOOL].subpath

#: The kinds of ``schema.json`` each template library kind holds.
RENDER_KINDS: dict[str, tuple[str, ...]] = {
    name: spec.schema_kinds for name, spec in library_entry.KINDS.items() if spec.schema_kinds
}


def local_exports_dir() -> Path:
    """The Local package's docx/markdown root: ``packages/local/exports/`` holding
    ``<package_id>/<version>/`` folders (the server library downloads into it)."""
    return package_store.local_root() / LOCAL_EXPORTS_SUBDIR


def local_reports_dir() -> Path:
    """The Local package's html root: ``packages/local/reports/``."""
    return package_store.local_root() / LOCAL_REPORTS_SUBDIR


def local_report_tools_dir() -> Path:
    """The Local package's report tools: ``packages/local/report_tools/``."""
    return package_store.local_root() / REPORT_TOOLS_SUBDIR


def project_exports_dir(project_path: Path) -> Path:
    """Project-tier package roots: ``<project>/config/templates/exports/``."""
    return Path(project_path) / "config" / "templates" / "exports"


#: How a source is written where a template or a tool is listed, when it is not the name of
#: its package (which is written as the package names itself: ``Procedo``, ``Local``).
_SOURCE_LABELS = {PROJECT_SOURCE: "Project"}


def source_label(pkg: ExportPackage | ReportTool) -> str:
    """Where *pkg* comes from as a list shows it (``[Project]``, ``[Procedo]``): its package's
    name, or ``Project`` for the project's own. A default remembers :func:`source_of`, never
    this."""
    return _SOURCE_LABELS.get(pkg.source, pkg.source)


def row_text(pkg: ExportPackage | ReportTool, kind: str = "", *, bare: bool = False) -> str:
    """How a template or a tool is listed, the Report card and Export report alike:
    ``PDF summary — v1.0.0  [Local]`` (*bare*: its title alone, a configuration folder's
    own), then `` · `` and its *kind* (``tool``, ``HTML``) when one is given."""
    text = pkg.title if bare else f"{pkg.title} — v{pkg.version}  [{source_label(pkg)}]"
    return f"{text} · {kind}" if kind else text


def where_from(pkg: ExportPackage | ReportTool) -> str:
    """Where *pkg* (a template or a report tool) comes from, in the user's words: ``project
    <name>`` for a project's own (the folder above its ``config/templates/<kind>/``), else the
    name of the package it is in. Asked of the tool or template found, never of its copy made for
    a run (:mod:`package_run`), whose folder is no project's."""
    if pkg.origin == "project":
        return f"project {pkg.root.parents[3].name}"
    return pkg.source


def project_reports_dir(project_path: Path) -> Path:
    """Project-tier roots for ``html`` report packages:
    ``<project>/config/templates/reports/``."""
    return Path(project_path) / "config" / "templates" / "reports"


def project_report_tools_dir(project_path: Path) -> Path:
    """A project's own report tools: ``<project>/config/templates/report_tools/``."""
    return Path(project_path) / "config" / "templates" / REPORT_TOOLS_SUBDIR


def load_export_package(
    folder: Path,
    source: str,
    schema_bytes: bytes | None = None,
    *,
    origin: str = "",
    package: str = "",
) -> ExportPackage:
    """Load one package folder, raising on anything malformed or incomplete; *schema_bytes*:
    its ``schema.json``'s bytes when they were read already (not read again); *source*,
    *origin*, *package*: :class:`ExportPackage`'s.

    Raises ``OSError`` when ``schema.json`` is unreadable,
    :class:`report_schema.SchemaError` (a ``ValueError``) on an invalid
    manifest, and ``ValueError`` when the manifest's ``template`` resolves
    outside *folder* (absolute path or ``..``) or the template file is
    missing. Discovery catches these and skips (never raises); the Templates
    tab surfaces them to the user before copying a package in."""
    folder = Path(folder)
    schema = _schema(folder, schema_bytes)
    if schema.get("kind") == report_schema.TOOL:
        raise ValueError("it is a report tool, not a template")
    return ExportPackage(
        package_id=schema["package_id"],
        version=schema["package_version"],
        title=schema.get("title") or schema["package_id"],
        kind=schema.get("kind") or "docx",
        root=folder,
        template_path=_file_in(folder, schema["template"], "template"),
        schema=schema,
        source=source,
        declared_sha256=library_entry.declared_sha256(library_entry.EXPORT, schema),
        origin=origin,
        package=package,
    )


def load_report_tool(
    folder: Path,
    source: str,
    schema_bytes: bytes | None = None,
    *,
    origin: str = "",
    package: str = "",
) -> ReportTool:
    """Load one report tool's folder (*source*, *origin*, *package*: :class:`ReportTool`'s),
    raising as :func:`load_export_package` does: on a manifest that is not a valid tool's, and on
    an entry outside *folder* or missing."""
    folder = Path(folder)
    schema = _schema(folder, schema_bytes)
    if schema.get("kind") != report_schema.TOOL:
        raise ValueError(f'it is not a report tool (kind "{report_schema.TOOL}")')
    return ReportTool(
        package_id=schema["package_id"],
        version=schema["package_version"],
        title=schema.get("title") or schema["package_id"],
        root=folder,
        entry=_file_in(folder, schema["entry"], "entry"),
        schema=schema,
        source=source,
        origin=origin,
        declared_sha256=library_entry.declared_sha256(library_entry.REPORT_TOOL, schema),
        package=package,
    )


def _schema(folder: Path, schema_bytes: bytes | None) -> dict:
    """*folder*'s ``schema.json``, validated (*schema_bytes*: its bytes, read already)."""
    if schema_bytes is None:
        return report_schema.load_schema(folder / "schema.json")
    return report_schema.schema_of(schema_bytes)


def _file_in(folder: Path, name: str, key: str) -> Path:
    """The file *name* of the package *folder* (its manifest's *key*); ``ValueError`` when it
    lies outside the folder or is missing."""
    path = folder / name
    # Resolved by realpath, which asks no stat of either: the is_file below is the one look.
    if Path(name).anchor or (  # a drive or a root: never the package's own
        Path(os.path.realpath(folder)) not in Path(os.path.realpath(path)).parents
    ):
        raise ValueError(f"{key} {name!r} resolves outside the package folder")
    if not path.is_file():
        raise ValueError(f"{key} file {name!r} missing from the package")
    return path


EXTRACTOR_FILENAME = "extract.py"
#: The file in the work folder the importer's answer is written to (:mod:`extract_child`).
IMPORT_ANSWER = "answer.json"
NO_ANSWER = "The importer gave no usable answer"


def prepare_import(pkg: ExportPackage) -> package_run.Snapshot | None:
    """The package's document importer (its ``extract.py``) copied and fingerprinted for one
    run (:func:`package_run.snapshot`); None when the package has none. On a worker.

    Raises:
        package_run.Refused: the package cannot run as it is (said in its text).
        OSError: its folder cannot be read or copied.
    """
    snap = package_run.snapshot(
        pkg.root, library_entry.EXPORT, pkg.package_id, pkg.version, pkg.origin, pkg.title
    )
    if (snap.package / EXTRACTOR_FILENAME).is_file():  # the copy's: the package is read once
        return snap
    package_run.discard(snap.work)
    return None


def import_command(snap: package_run.Snapshot, document: Path) -> list[str]:
    """The command that reads *document* with the snapshot's ``extract.py``
    (:mod:`procedo.core.extract_child`)."""
    return package_run.python_command(
        "-m",
        "procedo.core.extract_child",
        str(snap.package / EXTRACTOR_FILENAME),
        str(snap.package / "schema.json"),
        str(document),
        str(snap.work / IMPORT_ANSWER),
    )


def run_import(
    job: ProcessJob, snap: package_run.Snapshot, document: Path, title: str
) -> tuple[dict, list[str]]:
    """The values and warnings the snapshot's importer (of the format *title*) reads from
    *document*, run in *job* until it ends. On a worker; the caller deletes the work folder
    once the job is closed (:func:`package_run.discard`).

    Raises:
        package_run.Failed: it could not start, failed, or gave no usable answer.
        Stopped: the job was stopped.
    """
    try:
        ended = package_run.run(job, import_command(snap, document), snap.work)
    except OSError as exc:
        raise package_run.Failed(f"The importer of {title} could not start: {exc}") from exc
    if ended.code != 0:
        raise package_run.Failed(
            f"The importer of {title} failed (exit code {ended.code}). Nothing was imported.",
            ended.tail,
        )
    return read_import_answer(snap.work / IMPORT_ANSWER)


def read_import_answer(path: Path) -> tuple[dict, list[str]]:
    """The values and warnings in the importer's answer *path*: ``{"values": an object,
    "warnings": a list of texts or null}``, both keys there. The values' fit to the form is
    the form's check (:func:`report_schema.declared_values`).

    Raises:
        package_run.Failed: the answer is missing or of another shape.
    """
    try:
        answer = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise package_run.Failed(f"{NO_ANSWER}.") from exc
    if not isinstance(answer, dict) or not {"values", "warnings"} <= answer.keys():
        raise package_run.Failed(f"{NO_ANSWER}: it must hold values and warnings.")
    values, warnings = answer["values"], answer["warnings"]
    if not isinstance(values, dict):
        raise package_run.Failed(f"{NO_ANSWER}: the values must be a dictionary, not {values!r}.")
    if warnings is None:
        warnings = []
    if not isinstance(warnings, list) or not all(isinstance(w, str) for w in warnings):
        raise package_run.Failed(
            f"{NO_ANSWER}: the warnings must be a list of texts, not {warnings!r}."
        )
    return values, warnings


def project_folders(base: Path | None) -> list[Path]:
    """Each ``<base>/<folder>/schema.json`` is a project package; an unreadable
    root is logged and contributes nothing."""
    if base is None or not Path(base).is_dir():
        return []
    try:
        return [f for f in sorted(Path(base).iterdir()) if (f / "schema.json").is_file()]
    except OSError as exc:
        log.warning("skipping unreadable package tier %s: %s", base, exc)
        return []


#: One folder to load: ``(folder, source, what the loader is told of where it is)``.
_Folder = tuple[Path, str, dict[str, str]]


def _loaded(folders: list[_Folder]) -> list[ExportPackage]:
    """Each folder as a template (:func:`_each_loaded`)."""
    return _each_loaded(load_export_package, folders, "export package")


def _loaded_tools(folders: list[_Folder]) -> list[ReportTool]:
    """Each folder as a report tool (:func:`_each_loaded`)."""
    return _each_loaded(load_report_tool, folders, "report tool")


def _own(folders: list[Path]) -> list[_Folder]:
    """A project's own *folders*, to load."""
    return [(f, PROJECT_SOURCE, {"origin": "project"}) for f in folders]


def _of_the_packages(items: list[package_store.Item]) -> list[_Folder]:
    """The packages' *items*, to load (as templates or report tools): each told its package's
    id too."""
    return [
        (i.folder, i.package.name, {"origin": i.package.place, "package": i.package.id})
        for i in items
    ]


def _each_loaded(load: Callable[..., Any], folders: list[_Folder], what: str) -> list:
    """Each folder loaded by *load*; one that fails to load is logged (as a *what*) and
    skipped."""
    found = []
    for folder, source, where in folders:
        try:
            found.append(load(folder, source, **where))
        except (OSError, ValueError, AttributeError) as exc:
            log.warning("skipping %s %s: %s", what, folder, exc)
    return found


#: What the switched-on packages' templates were last read for (``package_store.places``), the
#: templates, their wording sets' folders and their report tools, found by the same scan; None:
#: not read yet.
_kept: tuple[tuple, list[ExportPackage], list[package_store.Item], list[ReportTool]] | None = None
#: How the GUI app reads them again off its GUI thread (:func:`read_off_the_gui_thread`);
#: ``_gui_wait`` None (a test, a server): a lookup reads them where it is asked.
_submit: Callable[..., object] | None = None
_gui_wait: Callable[..., object] | None = None
_GUI = threading.main_thread()  # the GUI app's GUI thread
#: The scans under way, by what they read for (``package_store.places``): a second asker for
#: the same places (another window's worker) waits for that scan and takes what it read, never
#: scanning the same packages beside it; an asker for other places (a package switched off
#: since) scans for its own, never waiting behind one that no longer answers it.
_scans: dict[package_store.Places, threading.Event] = {}
_scans_lock = threading.Lock()


def read_again() -> None:
    """The packages changed, or may have (one imported, removed, cloned, at another version,
    a template put in Local): every running app is told (``package_store.changed``) and their
    templates are read again here, now. On a worker: a scan of every package, so that the next
    window listing them finds them in memory."""
    package_store.changed()
    package_templates()


def wording_items() -> list[package_store.Item]:
    """The switched-on packages' wording sets (:mod:`wording_sets`), kept and read again as
    :func:`package_templates`."""
    return list(_from_the_packages()[1])


def package_templates(
    found: list[package_store.Package] | None = None,
    held_by: package_store.Held | None = None,
    places: package_store.Places | None = None,
) -> list[ExportPackage]:
    """The switched-on packages' exports and reports, in :mod:`package_store` order: from
    memory while what they were read for holds (``package_store.places``), else scanned. The
    first read is a scan of every package: Bench makes it on a worker when it starts. The GUI
    thread never scans them nor waits for a scan: the other app's change is read on a worker
    as soon as it is seen (:func:`_follow_the_other_app`), and a lookup there that finds them
    not read yet or stale waits for a read of its own behind the common wait, so a template
    removed is never handed to a report drawn after. *found*, *held_by*: the packages and their
    items as the caller listed them already, *places* what it read before that scan (one scan
    of them for every kind when not given)."""
    return list(_from_the_packages(found, held_by, places)[0])


def package_report_tools() -> list[ReportTool]:
    """The switched-on packages' report tools, kept and read again as :func:`package_templates`."""
    return list(_from_the_packages()[2])


def _from_the_packages(
    found: list[package_store.Package] | None = None,
    held_by: package_store.Held | None = None,
    places: package_store.Places | None = None,
) -> tuple[list[ExportPackage], list[package_store.Item], list[ReportTool]]:
    """What :func:`package_templates`, :func:`wording_items` and :func:`package_report_tools`
    answer, from their one scan."""
    global _kept
    if places is None:
        places = package_store.places()  # before the scan: a change during it is another answer
    kept = _kept
    if kept is not None and kept[0] == places:
        return kept[1:]
    if _gui_wait is not None and threading.current_thread() is _GUI:  # never waited on here
        return _gui_wait(_from_the_packages, name="templates-read", text="Reading the templates…")
    with _scans_lock:
        kept = _kept
        if kept is not None and kept[0] == places:
            return kept[1:]
        running = _scans.get(places)
        mine = running is None
        if mine:
            running = _scans[places] = threading.Event()
    if not mine:  # the scan for these places under way: its answer, not a scan beside it
        running.wait()
        kept = _kept
        if kept is not None and kept[0] == places:
            return kept[1:]
        return _from_the_packages(found, held_by, places)  # it failed, or another followed
    try:
        by_kind = package_store.items_of(
            "exports", "reports", "wording", REPORT_TOOLS_SUBDIR, found=found, held_by=held_by
        )
        wording = by_kind.pop("wording")
        tools = _loaded_tools(_of_the_packages(by_kind.pop(REPORT_TOOLS_SUBDIR)))
        loaded = _loaded(_of_the_packages([item for kind in by_kind.values() for item in kind]))
        _kept = (places, loaded, wording, tools)
        return loaded, wording, tools
    finally:
        with _scans_lock:
            del _scans[places]
        running.set()


def read_off_the_gui_thread(submit: Callable[..., object], wait: Callable[..., object]) -> None:
    """From the GUI app's start (Bench: ``off_gui.submit``, ``off_gui.wait``): the kept
    templates are never read again on its GUI thread. The other app's change is read on a
    worker (*submit*) as soon as the settings watch sees it; a lookup on the GUI thread that
    still finds them stale waits for a read of its own behind the common wait (*wait*)."""
    global _submit, _gui_wait
    _submit, _gui_wait = submit, wait
    app_settings.on_outside_change(_follow_the_other_app)


def _follow_the_other_app() -> None:
    """On the settings-watch thread, each time the settings file changed from outside: when
    the other app changed the packages (its mark, a package switched on or off), the kept
    templates are read again on a worker now, before a window asks for them."""
    kept = _kept
    if kept is not None and kept[0] != package_store.places():
        _submit(package_templates, name="templates-read")


def _in_discovery_order(project_path: Path | None, project_dir: Path | None) -> list[ExportPackage]:
    """Every template, in the order a lookup by id resolves: the project's own,
    then the switched-on packages' exports and reports in :mod:`package_store`
    order (:func:`package_templates`)."""
    if project_dir is None and project_path is not None:
        project_dir = project_exports_dir(project_path)
    own = _loaded(_own(project_folders(project_dir)))
    return own + package_templates()


def discover_export_packages(
    project_path: Path | None, *, project_dir: Path | None = None
) -> list[ExportPackage]:
    """Every template visible to *project_path*, sorted by (title, id, source).

    The project's own folders, then every item of the switched-on packages; none
    is hidden by another (see the module docstring). Discovery never raises.
    ``project_dir`` overrides the project root — for tests and the Templates tab."""
    return sorted(_in_discovery_order(project_path, project_dir), key=_title_order)


def _title_order(p: ExportPackage) -> tuple[str, str, str]:
    """The order templates are listed in: by title, then id, then source."""
    return (p.title, p.package_id, p.source)


def report_tools(project_path: Path | None) -> list[ReportTool]:
    """Every report tool visible to *project_path*, in discovery order: its own
    (:func:`project_report_tools_dir`, read at each call), then the switched-on packages'
    (:func:`package_report_tools`). None is hidden by another of the same id: each is listed with
    its source."""
    own_dir = project_report_tools_dir(project_path) if project_path is not None else None
    own = _loaded_tools(_own(project_folders(own_dir)))
    return own + package_report_tools()


#: A template or a report tool: where each comes from is said alike (:func:`source_of`).
Package = ExportPackage | ReportTool
_P = TypeVar("_P", ExportPackage, ReportTool)


def source_of(pkg: Package) -> str:
    """Where *pkg* (a template or a report tool) comes from, as a default, a report's record
    or the last report format used remembers it: :data:`PROJECT_SOURCE` for the project's own,
    else the id of its package (``procedo``: the built-in one); never a path, so it holds
    wherever the project is. ``""`` for a folder loaded outside discovery."""
    return PROJECT_SOURCE if pkg.origin == "project" else pkg.package


def offers(pkg: Package, package_id: str | None, source: str | None = None) -> bool:
    """Whether *pkg* is the template (or report tool) *package_id* from *source*
    (:func:`source_of`); with no source named (None or ``""``), whatever it comes from."""
    return pkg.package_id == package_id and (not source or source_of(pkg) == source)


def first_of(
    packages: Sequence[_P], package_id: str | None, source: str | None = None
) -> _P | None:
    """The template (or report tool) *package_id* among *packages* (in discovery order) that
    *source* offers (:func:`offers`); when none is named or it offers none (its package removed
    or switched off), the first with that id. None when none has it."""
    named = [p for p in packages if source and offers(p, package_id, source)]
    return (named or [p for p in packages if offers(p, package_id)] or [None])[0]


def package_ref(pkg: ExportPackage) -> dict[str, str]:
    """What an export's manifest is stamped with (``report_package``): the package's id,
    version and where it comes from (:func:`report_schema.package_ref`)."""
    return report_schema.package_ref(pkg.schema, source_of(pkg))


def stamped_by_another(sidecar: dict, pkg: ExportPackage) -> bool:
    """Whether *sidecar*'s ``report_package`` stamp names another template than *pkg*: another
    id, or the same id from elsewhere (:func:`offers`; another version of it is the same
    template, its fields mostly the same). An export form takes such values only when the user
    asks."""
    stamp = sidecar.get("report_package")
    return isinstance(stamp, dict) and not offers(pkg, stamp.get("id"), stamp.get("source"))


#: A default as ``origin`` remembers it: its template's id and where that comes from (None:
#: not said).
Stored = tuple[str | None, str | None]


def pick_default(
    packages: Sequence[ExportPackage], stored: Stored, builtin_id: str
) -> ExportPackage | None:
    """The template in effect among *packages* (in discovery order): the *stored* one
    (:func:`first_of`), else the first with *builtin_id*, else the first by title. None for no
    packages."""
    return (
        first_of(packages, *stored)
        or first_of(packages, builtin_id)
        or min(packages, key=_title_order, default=None)
    )


def templates_and_default(
    project_path: Path,
    kinds: Sequence[str],
    stored: Stored,
    builtin_id: str,
    *,
    project_dir: Path | None = None,
) -> tuple[list[ExportPackage], ExportPackage | None]:
    """The templates of *kinds* visible to *project_path*, in title order, and the one in
    effect among them (:func:`pick_default` of the *stored* default), from one discovery: what
    *Export Procedures* lists and preselects, and what the *Reports and exports* page stars."""
    found = [p for p in _in_discovery_order(project_path, project_dir) if p.kind in kinds]
    return sorted(found, key=_title_order), pick_default(found, stored, builtin_id)


def export_formats(
    project_path: Path,
    cfg: dict[str, Any] | None = None,
    kinds: Sequence[str] = RENDER_KINDS[library_entry.EXPORT],
) -> tuple[list[ExportPackage], ExportPackage | None]:
    """*Export Procedures*' formats for *project_path* and the one it preselects: the
    project's default, else the builtin Word report (:func:`templates_and_default`). *cfg*: its
    ``config.json`` when the caller read it already; *kinds*: those Studio's Word report takes."""
    if cfg is None:
        cfg = config_manager.read_unified_config(Path(project_path) / "config")
    stored = default_export_package_in(cfg)
    return templates_and_default(project_path, kinds, stored, BUILTIN_WORD_PACKAGE_ID)


def find_export_package(
    project_path: Path | None,
    package_id: str,
    source: str | None = None,
    *,
    project_dir: Path | None = None,
) -> ExportPackage | None:
    """The template *package_id* that *source* offers, else the first with that id in
    discovery order (:func:`first_of`), or None."""
    return first_of(_in_discovery_order(project_path, project_dir), package_id, source)


def _default_package(
    project_path: Path | None,
    *,
    key: str,
    builtin_id: str,
    kind: str | None,
    packages: Sequence[ExportPackage],
) -> ExportPackage | None:
    """The stored-default -> named-builtin -> first-discovered chain shared by
    :func:`get_default_export_package` and :func:`get_default_report_package`.

    *kind* filters the WHOLE chain, stored default included — a stored id
    whose package fails the filter (or is not discoverable at all) is skipped
    with a debug log and the chain continues. *packages*: the templates, in
    discovery order."""
    if kind is not None:
        packages = [p for p in packages if p.kind == kind]
    stored: Stored = (None, None)
    if project_path is not None:
        cfg = config_manager.read_unified_config(Path(project_path) / "config")
        stored = _default_in(cfg, key)
    if stored[0] is not None and all(p.package_id != stored[0] for p in packages):
        log.debug("stored %s %r not a usable %s package — skipped", key, stored[0], kind or "any")
    return pick_default(packages, stored, builtin_id)


def get_default_export_package(
    project_path: Path | None, kind: str | None = None, *, project_dir: Path | None = None
) -> ExportPackage | None:
    """The effective default package: the stored project default, else the
    built-in Word package, else the first discovered package, else None.

    *kind* filters the WHOLE chain, stored default included — a stored
    markdown default never satisfies a docx-only caller; it is skipped and
    the chain continues."""
    return _default_package(
        project_path,
        key=_DEFAULT_KEY,
        builtin_id=BUILTIN_WORD_PACKAGE_ID,
        kind=kind,
        packages=_in_discovery_order(project_path, project_dir),
    )


def report_templates(project_path: Path | None) -> list[ExportPackage]:
    """Every template a report of *project_path* is looked up among, in discovery order: its
    own reports (:func:`project_reports_dir`), then the switched-on packages' — read once for
    the lookups that take them (``discovered``)."""
    project_dir = project_reports_dir(project_path) if project_path is not None else None
    return _in_discovery_order(project_path, project_dir)


def get_default_report_package(
    project_path: Path | None, *, discovered: Sequence[ExportPackage] | None = None
) -> ExportPackage | None:
    """The effective default ``html`` report package (results-report render):
    the stored ``origin.default_report_package``, else the built-in HTML
    package, else the first discovered html package, else None. Project-tier
    html packages live under :func:`project_reports_dir`; with *project_path*
    None (preview / single-test paths) the builtin resolves. *discovered*:
    :func:`report_templates`, when the caller read them already."""
    return _default_package(
        project_path,
        key=_REPORT_DEFAULT_KEY,
        builtin_id=BUILTIN_HTML_PACKAGE_ID,
        kind="html",
        packages=report_templates(project_path) if discovered is None else discovered,
    )


def find_report_package(
    project_path: Path | None,
    package_id: str,
    version: str,
    source: str | None = None,
    *,
    also: Sequence[Path] = (),
    discovered: Sequence[ExportPackage] | None = None,
) -> ExportPackage | None:
    """The ``html`` report package *package_id* at exactly *version* on this PC, or None,
    among: the templates discovered for *project_path* (its own, the switched-on packages'),
    that version in this PC's library (:func:`local_reports_dir`, Local's, which keeps every
    version downloaded), and that version under each of *also*: folders no discovery scans,
    laid out ``<source>/<id>/<version>`` (where a project zip's carried templates are kept,
    each by where it came from). With *source* (:func:`source_of`), only the one it offers:
    another's of the same id and version is not it; without, the first. Another version of it
    is not it either. *discovered*: :func:`report_templates`, when the caller read them
    already."""
    found = report_templates(project_path) if discovered is None else discovered
    found = [p for p in found if (p.kind, p.version) == ("html", version)]
    found += _at_version(local_reports_dir(), package_id, version, package_store.LOCAL_ID)
    for root in also:
        places = [root / source] if source and paths.is_safe_name(source) else _subfolders(root)
        for place in places:
            found += _at_version(place, package_id, version, place.name)
    if source:
        return next((p for p in found if offers(p, package_id, source)), None)
    return first_of(found, package_id)


def _at_version(root: Path, package_id: str, version: str, package: str) -> list[ExportPackage]:
    """The ``html`` template *package_id* at *version* under *root* (``<id>/<version>``), from
    the package *package* (its id), or none."""
    try:
        pkg = load_export_package(
            root / package_id / version, package_store.LOCAL_NAME, origin="local", package=package
        )
    except (OSError, ValueError) as exc:
        log.debug("report template %s@%s not in %s: %s", package_id, version, root, exc)
        return []
    return [pkg] if (pkg.kind, pkg.package_id, pkg.version) == ("html", package_id, version) else []


def _subfolders(root: Path) -> list[Path]:
    """The folders in *root*, by name (none when it cannot be read)."""
    try:
        return sorted(p for p in root.iterdir() if p.is_dir())
    except OSError:
        return []


def _get_default_id(project_path: Path, key: str) -> str | None:
    return _default_id_in(config_manager.read_unified_config(Path(project_path) / "config"), key)


def _default_id_in(cfg: dict[str, Any], key: str) -> str | None:
    origin = cfg.get("origin")
    return origin.get(key) if isinstance(origin, dict) else None


def _default_in(cfg: dict[str, Any], key: str) -> Stored:
    """The default *key* of *cfg* (read already) and where it comes from (``key_source``)."""
    return _default_id_in(cfg, key), _default_id_in(cfg, key + _SOURCE)


def _set_default_id(
    project_path: Path, key: str, package_id: str | None, source: str | None = None
) -> None:
    """The default *key* set to *package_id* (None: removed), and where it comes from to
    *source* (``key_source``; None or ``""``: not said, the first with that id)."""
    config_dir = Path(project_path) / "config"
    section = config_manager.read_config_section(config_dir, "origin")
    for name, value in ((key, package_id), (key + _SOURCE, package_id and source)):
        if value:
            section[name] = value
        else:
            section.pop(name, None)
    config_manager.write_config_section(config_dir, "origin", section)


def _drop_default(project_path: Path, key: str, package_id: str) -> None:
    """Drop the default *key* when it names the project's own *package_id* (removed): its id
    with no source or the project's; one read of ``config.json``, written only then; raises,
    writing nothing, when it cannot be read."""
    config_dir = Path(project_path) / "config"
    data = config_manager.load_unified_config(config_dir)
    origin = data.get("origin")
    if not isinstance(origin, dict) or origin.get(key) != package_id:
        return
    if origin.get(key + _SOURCE) not in (None, "", PROJECT_SOURCE):
        return  # another's, of the same id: still there
    origin.pop(key)
    origin.pop(key + _SOURCE, None)
    config_manager.write_unified_config(config_dir, data)


def drop_default_export_package(project_path: Path, package_id: str) -> None:
    """:func:`_drop_default` of the export default."""
    _drop_default(project_path, _DEFAULT_KEY, package_id)


def drop_default_report_package(project_path: Path, package_id: str) -> None:
    """:func:`_drop_default` of the html-report default."""
    _drop_default(project_path, _REPORT_DEFAULT_KEY, package_id)


def get_default_export_package_id(project_path: Path) -> str | None:
    """The stored default package id (``origin.default_export_package``), or None."""
    return _get_default_id(project_path, _DEFAULT_KEY)


def set_default_export_package_id(
    project_path: Path, package_id: str | None, source: str | None = None
) -> None:
    """Persist the project's default package id and where it comes from (:func:`source_of`);
    None removes both."""
    _set_default_id(project_path, _DEFAULT_KEY, package_id, source)


def default_ids_in(cfg: dict[str, Any]) -> dict[str, str]:
    """The defaults that a project's or a configuration template's ``config.json`` (*cfg*, read
    already) names, by their ``origin`` key; one not named is not there."""
    named = {key: _default_id_in(cfg, key) for key in DEFAULT_KEYS}
    return {key: package_id for key, package_id in named.items() if package_id}


def default_export_package_in(cfg: dict[str, Any]) -> Stored:
    """The export default of a project's ``config.json`` read already, and where it comes from."""
    return _default_in(cfg, _DEFAULT_KEY)


def default_report_package_in(cfg: dict[str, Any]) -> Stored:
    """The html-report default of a project's ``config.json`` read already, and where it comes
    from."""
    return _default_in(cfg, _REPORT_DEFAULT_KEY)


def get_default_report_package_id(project_path: Path) -> str | None:
    """The stored default report package id (``origin.default_report_package``), or None."""
    return _get_default_id(project_path, _REPORT_DEFAULT_KEY)


def set_default_report_package_id(
    project_path: Path, package_id: str | None, source: str | None = None
) -> None:
    """Persist the project's default html-report package id and where it comes from
    (:func:`source_of`); None removes both."""
    _set_default_id(project_path, _REPORT_DEFAULT_KEY, package_id, source)


def get_default_wording_package_id(project_path: Path) -> str | None:
    """The stored wording set id (``origin.default_wording_package``), or None."""
    return _get_default_id(project_path, _WORDING_DEFAULT_KEY)


def default_wording_package_id_in(cfg: dict[str, Any]) -> str | None:
    """:func:`get_default_wording_package_id` of a project's ``config.json`` read already."""
    return _default_id_in(cfg, _WORDING_DEFAULT_KEY)


def set_default_wording_package_id(project_path: Path, package_id: str | None) -> None:
    """Persist the project's wording set id; None removes the key."""
    _set_default_id(project_path, _WORDING_DEFAULT_KEY, package_id)


def drop_default_wording_package(project_path: Path, package_id: str) -> None:
    """:func:`_drop_default` of the wording set."""
    _drop_default(project_path, _WORDING_DEFAULT_KEY, package_id)
