"""A run's test version as History, the detail panel and the report say it, and what it ran
(docs/plans/test_release_design.md, "Runs"; slice 2). Qt-free.

What a run recorded (``run_provenance.MADE``: ``test_version``, ``test_version_edited``,
``definition_sha256``) reads as the release it ran, ``v4`` (green); a draft from one,
``Draft (from v4)`` (amber); or a draft of a test never released, ``Draft`` (grey) — a run from
before versions too: no release ran. A draft is told apart from another by its short
fingerprint, the first 8 hex of what ran.

What a run ran: a run of a draft keeps its documents among its own files (``definition/``,
``run_provenance.keep_documents``); a run of a release points to it, and the release's file holds
them while its fingerprint is the one the run recorded. A run that kept neither (one made before
runs kept them) has nothing to show: the report reads the project's files for it, as before. A run
folder that does not answer, or a copy its manifest lists that is not all there, is not one that
kept nothing (:func:`run_copy`).
"""

from __future__ import annotations

import logging
import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from . import run_provenance, run_record, test_format, test_release
from .evidence_missing import DAMAGED, NOT_FOUND, listed, missing_files, missing_text
from .evidence_shared_manifest import MANIFEST
from .evidence_store_fs import read_json_file

log = logging.getLogger(__name__)

#: The report's amber line under a run on a draft, and what it adds when the procedure shown is
#: the one that ran.
DRAFT_WARNING = "This run used a draft, not a released version."
SHOWN_AS_RAN = "Its procedure is shown as it ran."
#: What the amber line says instead when what the run ran could not be read and the person made
#: the report anyway (its reason): the steps shown are the test's as it is now.
NOT_READ = "Its procedure could not be read ({}): the steps are shown as the test is now."
#: What a click on the version of a run that kept nothing to show says.
NOT_KEPT = (
    "The documents this run ran with were not kept: it ran before runs kept them, or its "
    "release's file is not in the project or was changed by hand."
)


@dataclass(frozen=True)
class RunVersion:
    """What a run recorded of its test's version."""

    number: int | None  # the release it ran, or the one its draft comes from
    draft: bool  # what ran is no release's
    fingerprint: str  # the sha256 of what ran; "" not recorded

    @property
    def known(self) -> bool:
        """The run recorded a version or a fingerprint (OpenHTF's own JSON records neither)."""
        return self.number is not None or self.draft

    @property
    def label(self) -> str:
        """The chip's text: ``v4``, ``Draft (from v4)``, ``Draft``; ``""`` when not known."""
        if self.number is not None:
            return f"Draft (from v{self.number})" if self.draft else f"v{self.number}"
        return "Draft" if self.draft else ""

    @property
    def tone(self) -> str:
        """The chip's tone: a release green, a draft from one amber, any other draft grey."""
        if self.number is not None:
            return "warning" if self.draft else "success"
        return "neutral"

    @property
    def short(self) -> str:
        """The fingerprint's first 8 hex, shown beside a draft's chip (``""`` for a release)."""
        return self.fingerprint[:8] if self.draft else ""

    @property
    def text(self) -> str:
        """The version as one line of text: ``v4``, ``Draft (from v4) · a1b2c3d4``."""
        return " · ".join(x for x in (self.label, self.short) if x)


def of(fields: Mapping) -> RunVersion:
    """The version a run recorded in *fields* (its manifest's or its record's
    ``metadata.procedo``: ``run_provenance.made``)."""
    number = fields.get("test_version")
    number = number if type(number) is int and number >= 1 else None
    digest = fields.get("definition_sha256")
    digest = digest if isinstance(digest, str) else ""
    edited = bool(fields.get("test_version_edited"))
    return RunVersion(number, edited if number is not None else bool(digest or edited), digest)


def older(fields: Mapping, current: int | None) -> str:
    """``older version (now v5)`` when the test's latest release now, *current*, is later than
    the one the run ran or comes from; ``""`` otherwise."""
    if run_provenance.OLDER in run_provenance.version_flags(dict(fields), current):
        return f"{run_provenance.OLDER} (now v{current})"
    return ""


def history_text(fields: Mapping, current: int | None) -> str:
    """A run's version as a history row's text says it: ``v3``, ``v3 · older version (now v5)``,
    ``Draft (from v4) · a1b2c3d4``, ``Draft · a1b2c3d4``; ``""`` for a run that recorded none."""
    return " · ".join(x for x in (of(fields).text, older(fields, current)) if x)


def report_fields(result: dict | None, as_ran: bool = False, unread: str = "") -> dict[str, str]:
    """The report template's per-test keys of the run's version: ``test_version_label`` (what
    follows "Test version: ", :attr:`RunVersion.text`) and ``test_version_warning`` (the amber
    line under a run on a draft, saying the procedure is shown as it ran when *as_ran*); each
    ``""`` when it does not apply. *unread*: why what the run ran could not be read (the report
    was made anyway, :func:`run_reads.read_what_ran`): the line says so with its reason, the
    draft's sentence first for a run on a draft."""
    version = of(run_record.procedo(result or {}))
    said = [DRAFT_WARNING] if version.draft else []
    if unread:
        said.append(NOT_READ.format(unread.rstrip(".")))
    elif said and as_ran:
        said.append(SHOWN_AS_RAN)
    return {"test_version_label": version.text, "test_version_warning": " ".join(said)}


def unread_reason(exc: Exception) -> str:
    """Why what a run ran could not be read, as a report says it: the system's words for a
    folder or a file that did not answer (no path of this PC: the report's record names none),
    else the error's own (a file of the copy missing: ``File missing: …``)."""
    return (getattr(exc, "strerror", None) or str(exc) or type(exc).__name__).rstrip(".")


def error_text(exc: BaseException) -> str:
    r"""An error as a person reads it on screen (Test details › Results, the report's question):
    an OSError's system words and the path they are about as typed, ``No such file or directory
    (\\files01\tests\run)`` — never Python's ``[Errno 2] … '\\\\files01\\tests\\run'``;
    its words alone with no path; a copy's missing files in their own words
    (:class:`CopyMissing`); any other error's own text, else its type's name."""
    if isinstance(exc, OSError) and not isinstance(exc, CopyMissing) and exc.strerror:
        words = exc.strerror.rstrip(".")
        return f"{words} ({exc.filename})" if exc.filename is not None else words
    return str(exc) or type(exc).__name__


@dataclass(frozen=True)
class Ran:
    """The documents a run ran with, by their names, and where they were found."""

    documents: dict[str, bytes]
    release: bool  # the release's file holds them; False: the run's own copy

    @property
    def procedure(self) -> bytes | None:
        """The ``procedure.json`` that ran (None: a code test, which has none)."""
        return self.documents.get("procedure.json")


def run_copy(run_dir: Path, kept: Kept | None = None) -> dict[str, bytes]:
    """The documents the run in *run_dir* kept (its ``definition/`` files), by their names;
    ``{}`` when it kept none: its folder answers, lists no ``definition/`` and its manifest gives
    no file the role ``definition``. A folder that does not answer raises OSError, never ``{}``:
    a share that went away says FileNotFoundError for every path on it, so a ``definition/`` not
    found proves nothing until its folder lists. So does a folder of the copy that cannot be
    listed, or a file of it that cannot be read; a file of the copy the manifest lists that
    is not there to read (:func:`copy_missing`); and a copy beside no manifest, which nothing
    can prove whole (a copy deleted part way) — on every storage, what the run kept is read
    back whole or the read fails. The manifest is read once, before the copy: a delete going
    on meanwhile cannot take it between the copy's read and its check. *kept*: the manifest and
    the files missing as the caller read them in *run_dir* a moment ago: not read again, the
    copy checked against the bytes read instead."""
    with os.scandir(run_dir) as entries:  # the folder answers, or this raises
        has_copy = any(e.name == run_provenance.DEFINITION and e.is_dir() for e in entries)
    manifest = read_json_file(Path(run_dir) / MANIFEST) if kept is None else kept.manifest
    if has_copy and not manifest:
        raise CopyMissing({MANIFEST: NOT_FOUND})
    folder = Path(run_dir) / run_provenance.DEFINITION
    documents = (
        {name: path.read_bytes() for name, path in run_provenance.tree_files(folder, _unlisted)}
        if has_copy
        else {}
    )
    # What the folder holds is read: the rest is missing.
    lost = copy_missing(run_dir, manifest, kept, documents)
    if lost:
        raise CopyMissing(lost)
    return documents


@dataclass(frozen=True)
class Kept:
    """A run folder's manifest and its files missing (``evidence_missing.missing_files``), as a
    reader read them already (``run_reads.kept_files``)."""

    manifest: dict
    missing: Mapping[str, str]


def copy_missing(
    run_dir: Path,
    manifest: dict | None = None,
    kept: Kept | None = None,
    documents: Mapping[str, bytes] | None = None,
) -> dict[str, str]:
    """``{name: why}`` of each file of the run's copy its manifest (*manifest*: read already)
    lists that is not there to read (:func:`evidence_missing.missing_files`); ``{}`` for none. A
    server store's run says why it did not give the file (``.missing.json``), a folder store's
    the file's absence or its size. *kept* (:class:`Kept`) with *documents*, the copy's files
    just read by their names in it: each file is checked against the bytes read, its why taken
    from the files found missing a moment ago, without a look at the disk again."""
    if kept is None or documents is None or manifest is None:
        return missing_files(Path(run_dir), manifest, role=run_provenance.DEFINITION)
    lost: dict[str, str] = {}
    for entry in listed(manifest, run_provenance.DEFINITION):
        name = str(entry.get("name", ""))
        data = documents.get(name.removeprefix(f"{run_provenance.DEFINITION}/"))
        if data is None:
            lost[name] = kept.missing.get(name, NOT_FOUND)
        elif len(data) != entry.get("size"):
            lost[name] = DAMAGED
    return lost


class CopyMissing(OSError):
    """Files of a run's copy its manifest lists that the store did not give back: its text
    names each with why, as the report names a missing file (:func:`evidence_missing.missing_text`:
    ``File missing: definition/procedure.json (not found)``), joined by ``; ``."""

    def __init__(self, lost: Mapping[str, str]) -> None:
        super().__init__("; ".join(missing_text(name, why) for name, why in lost.items()))
        self.lost = dict(lost)

    @property
    def lasting(self) -> bool:
        """Reading again cannot help: every file is proven not there or damaged, none is one
        the storage did not answer for."""
        return all(why in (NOT_FOUND, DAMAGED) for why in self.lost.values())


def can_retry(exc: BaseException) -> bool:
    """Whether reading what a run ran again may answer otherwise: not when its copy's missing
    files are all proven not there or damaged (:attr:`CopyMissing.lasting`); a folder or a
    storage that did not answer may answer next time."""
    return not (isinstance(exc, CopyMissing) and exc.lasting)


def _unlisted(exc: OSError) -> None:
    """A folder of a run's copy that does not list: the copy cannot be read whole."""
    raise exc


def record_copy(record: object) -> dict[str, bytes]:
    """The documents a run kept inside its record (a project that keeps a run in one file:
    ``metadata.procedo.definition``), by their names; ``{}`` for none, or one that does not
    decode (logged)."""
    found = (
        run_record.procedo(record).get(run_provenance.DEFINITION)
        if isinstance(record, dict)
        else None
    )
    if not isinstance(found, dict):
        return {}
    try:
        return {str(name): test_release.decoded(value) for name, value in found.items()}
    except (ValueError, TypeError, KeyError, AttributeError) as exc:
        log.warning("The documents kept inside a run's record do not decode: %s", exc)
        return {}


def what_ran(
    fields: Mapping,
    project_root: Path | None,
    run_dir: Path | None,
    record: object = None,
    kept: Kept | None = None,
) -> Ran | None:
    """What the run that recorded *fields* ran with: its own copy (a draft: its ``definition/``
    files, or inside its *record*), else the release it points to when its file holds what ran
    (the fingerprint the run recorded), under the test id the run recorded (a test deleted or
    renamed since keeps its releases under it); None when none is there. Reads the run's folder
    and the project's ``releases/``: never on the GUI thread for a share. A run folder that does
    not answer, or a file of its copy that cannot be read or is missing (:func:`run_copy`: one
    its manifest lists that the store did not give back), raises that OSError
    unless the record or the release holds what ran: never None, which would show the
    procedure as the project holds it now as if the run had kept nothing. *kept*: *run_dir*'s
    manifest and files missing, read already (:func:`run_copy`)."""
    version = of(fields)
    if not version.known:
        return None
    unread: OSError | None = None
    try:
        copy = run_copy(run_dir, kept) if run_dir is not None else {}
    except OSError as exc:  # said only if nothing else holds what ran
        unread, copy = exc, {}
    copy = copy or record_copy(record)
    if copy:
        return Ran(copy, release=False)
    test_id = fields.get(test_format.TEST_ID)
    if version.number is not None and not version.draft and project_root is not None:
        docs = test_format.is_test_id(test_id) and test_release.release_documents(
            Path(project_root), test_id, version.number, version.fingerprint
        )
        if docs:  # the documents the run's fingerprint names: what any copy of it holds
            return Ran(docs, release=True)
    if unread is not None:
        raise unread
    return None
