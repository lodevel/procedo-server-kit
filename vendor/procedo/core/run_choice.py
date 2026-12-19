"""What a run of a test runs: its files, or one of its releases (docs/plans/test_release_design.md,
"Runs"; slice 3). Qt-free.

Every way Bench starts a run — Run on the ticked tests (a scenario, a group), *Run version…*,
the interactive run, a code test's child — asks :func:`to_run` once, at the test's start: the
documents it answers are what the runner copies and runs (``run_provenance.read_start``,
``read_code_start``, ``for_run``), and what the run records (the release they are, or the
draft).

- *pick* None: the project's setting decides (``config.json`` → ``runs.what_runs``,
  ``config_manager.read_what_runs``). *The test's files* (the default) runs them: a draft, or the
  release they equal. *The latest release* runs the test's latest trusted release — its files
  when they are that release —, its draft when it has none.
- :data:`DRAFT`: the test's files, whatever the setting (*Run version…*'s draft).
- A number: that release (*Run version…*), for this run only: the test's files are never
  touched. A release whose file is not trusted (changed by hand) cannot run
  (:class:`CannotRun`).

A release keeps its documents as they were released, the test's id in them. A test renamed since
runs them under its current id (:func:`with_id`: the ``"id"`` of ``procedure.json`` and the
text's ``# <id>`` line written as a rename writes them), so the run records that release exactly
as a run of the renamed files would.
"""

from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path

from . import config_manager, test_format, test_release
from .evidence_store import FUNCTIONS

log = logging.getLogger(__name__)

#: *Run version…*'s pick of the test's files.
DRAFT = "draft"
#: What a run is told to run: None (the setting decides), :data:`DRAFT`, or a release's number.
Pick = int | str | None

#: Why a release cannot be chosen (*Run version…*), and why a run of it does not start.
ALTERED = "Its file was changed by hand: it is not trusted."
NOTHING_RUNS = "The test's files have nothing that runs."
NO_SUCH = "v{number} is not a release of this test."
#: The test list's note beside the release that runs, when the files are a draft.
NEWER_DRAFT = "a newer draft exists"


class CannotRun(Exception):
    """A pick that cannot run; the message is for the user."""


@dataclass(frozen=True)
class ToRun:
    """The documents a run runs, by their names (``test_release.documents``), of format *fmt*."""

    fmt: str
    documents: dict[str, bytes]
    #: The release whose file they come from; None: the test's files.
    release: int | None = None
    #: The test's hidden id, its ``test.json`` read with its files (``test_release
    #: .read_documents``); None: not read, a reader reads it.
    test_id: str | None = None
    #: For a release :func:`latest` runs over the test's files (a newer draft): those files as
    #: it read them — the run's bench values come from their test.py, never read again
    #: (``guided_manual_open``); None: not read.
    draft: dict[str, bytes] | None = None
    #: The test's releases as :func:`latest` or :func:`release` read them (``releases_by_id``, under
    #: :attr:`test_id`): the version the run records comes from them, never read again
    #: (``run_provenance``); None: not read, a reader reads them.
    releases: list[test_release.Release] | None = None


def mode(project_root: Path) -> str:
    """The project's *What Run runs*: ``config_manager.RUNS_FILES`` or ``RUNS_LATEST``."""
    return config_manager.read_what_runs(Path(project_root) / "config")


def runs_files(what_runs: str, pick: Pick) -> bool:
    """Whether a run told *pick* under the setting *what_runs* runs the test's files, decided
    without reading them."""
    return pick == DRAFT or (pick is None and what_runs != config_manager.RUNS_LATEST)


def to_run(project_root: Path, test: str, pick: Pick = None, what_runs: str = "") -> ToRun:
    """What a run of *test* told *pick* runs (the module's docstring), *what_runs* the setting
    (read from the project when ""). Raises :class:`CannotRun` (the message for the user), and
    OSError for a file that cannot be read."""
    root = Path(project_root)
    if runs_files(what_runs or mode(root), pick):
        return files(root, test)
    if pick is None:
        return latest(root, test)
    return release(root, test, int(pick))


def files(project_root: Path, test: str) -> ToRun:
    """The test's files as they are now, with its id."""
    fmt, docs, test_id = test_release.read_documents(Path(project_root), test)
    return ToRun(fmt, docs, test_id=test_id)


def latest(project_root: Path, test: str) -> ToRun:
    """The latest release that runs: the files when they are the latest release, else the newest
    trusted release file; the files (a draft) when there is none."""
    root = Path(project_root)
    now = files(root, test)
    releases = _releases(root, now)
    state = test_release.state_of(root, test, now.fmt, now.documents, releases)
    return replace(_latest_of(test, now, state, releases), releases=releases)


def _releases(root: Path, now: ToRun) -> list[test_release.Release]:
    """The test's releases, read under the id read with its files *now* (:func:`files`)."""
    return test_release.releases_by_id(root, now.test_id or "")


def _latest_of(test: str, now: ToRun, state, releases: list) -> ToRun:
    """:func:`latest` of the test's files *now*, their *state* and its *releases*, read already."""
    if state.number is not None and state.number == state.latest:
        return now
    return _newest(test, now, releases)


def _newest(test: str, now: ToRun, releases: list) -> ToRun:
    """The newest trusted release of *releases* (the test's, read already), else *now*."""
    for found in reversed(releases):
        if runnable(found):
            return replace(of_release(found, test, now.test_id), draft=now.documents)
    return now


def release(project_root: Path, test: str, number: int) -> ToRun:
    """Release *number* of *test*. Raises :class:`CannotRun` when it is not there or not
    trusted."""
    root = Path(project_root)
    test_id = test_release.test_id_of(root, test)
    releases = test_release.releases_by_id(root, test_id)
    found = next((r for r in releases if r.number == number), None)
    if found is None:
        raise CannotRun(NO_SUCH.format(number=number))
    if found.altered:
        raise CannotRun(ALTERED)
    return replace(of_release(found, test, test_id), releases=releases)


def runnable(found: test_release.Release) -> bool:
    """A release whose file is trusted."""
    return not found.altered


def of_release(found: test_release.Release, test: str, test_id: str | None = None) -> ToRun:
    """*found*'s documents, as they run for *test* now (:func:`with_id`); *test_id*: the test's
    hidden id, read with its releases (None: not read)."""
    return ToRun(found.fmt, with_id(found.documents or {}, test), found.number, test_id)


# ---- The test's id ---------------------------------------------------------------------------


def with_id(docs: dict[str, bytes], test: str) -> dict[str, bytes]:
    """*docs* holding *test* as their id: unchanged when they hold it; else ``procedure.json``
    and ``procedure_text.md`` written as a rename writes the test's (Studio's ``rename_test``:
    each read as text, the ``"id"`` set — ``force_json_id`` — and the ``# <id>`` line forced —
    ``force_text_id_line`` —, written with this platform's line endings)."""
    if not _renamed(docs, test):
        return dict(docs)
    out = dict(docs)
    for name, fixer in (("procedure_text.md", _text_id), ("procedure.json", _json_id)):
        if name in out:
            text = _as_text(out[name])
            if text is not None:
                out[name] = fixer(text, test).replace("\n", os.linesep).encode("utf-8")
    return out


def _renamed(docs: dict[str, bytes], test: str) -> bool:
    """*docs* hold another id than *test*: ``procedure.json``'s ``"id"``, or the text's
    ``# <id>`` first line."""
    proc = _as_text(docs.get("procedure.json", b""))
    if proc:
        try:
            parsed = json.loads(proc)
        except ValueError:
            parsed = None
        if isinstance(parsed, dict) and "id" in parsed and parsed["id"] != test:
            return True
    first = (_as_text(docs.get("procedure_text.md", b"")) or "").split("\n", 1)[0].lstrip()
    return first.startswith("#") and not first.startswith("##") and first != f"# {test}"


def _as_text(data: bytes) -> str | None:
    """*data* read as a text file is (UTF-8, every line ending one ``\\n``); None: no UTF-8."""
    try:
        return data.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
    except UnicodeDecodeError:
        return None


def _json_id(content: str, test: str) -> str:
    """Studio's ``force_json_id``: the top-level ``"id"`` set; invalid JSON kept as it is."""
    try:
        data = json.loads(content)
    except ValueError:
        return content
    if not isinstance(data, dict) or data.get("id") == test:
        return content
    data["id"] = test
    return json.dumps(data, indent=2, ensure_ascii=False)


def _text_id(content: str, test: str) -> str:
    """Studio's ``force_text_id_line``: line 1 is ``# <test>`` (a ``## Section`` first line is
    content: the header goes above it)."""
    header = f"# {test}"
    if not content:
        return header + "\n"
    first, newline, rest = content.partition("\n")
    stripped = first.lstrip()
    if stripped.startswith("#") and not stripped.startswith("##"):
        return header + newline + rest
    return header + "\n" + content


# ---- Run version… ----------------------------------------------------------------------------


@dataclass(frozen=True)
class Choice:
    """One row of *Run version…*."""

    pick: int | str  # DRAFT, or the release's number
    label: str  # "Draft (from v4)", "v4"
    detail: str  # "the test's files now · changed today 13:58", '2 Nov, bob · "the note"'
    latest: bool = False  # the newest release
    reason: str = ""  # why it cannot be chosen; "" it can
    #: What it runs ("Show its procedure…"); None when it cannot run.
    runs: ToRun | None = None


@dataclass(frozen=True)
class Choices:
    """*Run version…* of a test: its rows, the draft first then each release newest first, and
    the one Run runs now (the setting's: chosen at first)."""

    test: str
    rows: list[Choice]
    chosen: int | str | None


def choices(project_root: Path, test: str, now: datetime | None = None) -> Choices:
    """*test*'s :class:`Choices`. Reads the test's files and its releases: never on the GUI
    thread for a share. An unreadable file raises OSError."""
    root = Path(project_root)
    current = files(root, test)
    releases = _releases(root, current)
    state = test_release.state_of(root, test, current.fmt, current.documents, releases)
    now = now or datetime.now().astimezone()
    rows = []
    if state.number is None:
        rows.append(_draft_row(root, test, current, state, now))
    newest = state.latest
    for found in test_release.newest_first(releases):
        rows.append(_release_row(test, found, found.number == newest, now, current.test_id))
    return Choices(test, rows, _chosen(root, test, state, current, releases))


def _draft_row(root, test, current: ToRun, state, now: datetime) -> Choice:
    changed = changed_at(root, test, current.documents)
    detail = "the test's files now"
    if changed is not None:
        detail += f" · changed {_day(changed, now)} {changed:%H:%M}"
    reason = "" if state.fingerprint else NOTHING_RUNS
    return Choice(DRAFT, state.label, detail, reason=reason, runs=None if reason else current)


def _release_row(test, found, newest: bool, now: datetime, test_id: str | None) -> Choice:
    label = f"v{found.number}"
    if found.altered:
        return Choice(found.number, label, "", newest, ALTERED)
    runs = of_release(found, test, test_id)
    return Choice(found.number, label, release_detail(found, now), newest, runs=runs)


def _chosen(root: Path, test: str, state, current: ToRun, releases: list) -> int | str | None:
    """What Run runs now (the setting's), as a row's pick; the test's files *current*, their
    *state* and its *releases* as read already."""
    if mode(root) == config_manager.RUNS_LATEST:
        runs = _latest_of(test, current, state, releases)
        if runs.release is not None:
            return runs.release
    return DRAFT if state.number is None else state.number


def release_detail(found: test_release.Release, now: datetime) -> str:
    """``2 Nov, bob · "the note"``: when, by whom, the note; each part only when known."""
    when = ""
    try:
        when = _day(datetime.fromisoformat(found.released_at).astimezone(), now)
    except ValueError:
        pass
    head = ", ".join(x for x in (when, found.released_by) if x)
    return " · ".join(x for x in (head, f'"{found.note}"' if found.note else "") if x)


def _day(at: datetime, now: datetime) -> str:
    """``today``, ``2 Nov``, or ``2 Nov 2025`` in another year."""
    if at.date() == now.date():
        return "today"
    return f"{at.day} {at:%b}" + (f" {at.year}" if at.year != now.year else "")


def changed_at(project_root: Path, test: str, docs: dict[str, bytes]) -> datetime | None:
    """When the newest of the documents *docs* names last changed on disk, local time; None
    when none answers."""
    root = Path(project_root)
    times = []
    for name in docs:
        path = root / name if name.split("/", 1)[0] == FUNCTIONS else root / "tests" / test / name
        try:
            times.append(path.stat().st_mtime)
        except OSError:
            continue
    return datetime.fromtimestamp(max(times)).astimezone() if times else None


# ---- The test list ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RowVersion:
    """What a test's row in Bench's list shows of its version: a chip and a note beside it."""

    label: str  # "v4", "Draft (from v4)", "Draft"; with the latest release: "runs v4"
    tone: str  # the chip's tone (test_release.State.tone's)
    note: str = ""  # NEWER_DRAFT, amber, beside "runs vN" when the files are a draft


def row_version(project_root: Path, test: str, what_runs: str) -> RowVersion:
    """*test*'s :class:`RowVersion` under the setting *what_runs*: its files' chip as Studio
    shows it with *The test's files*; ``runs vN`` (and :data:`NEWER_DRAFT` when the files are a
    draft) with *The latest release*, ``runs Draft`` for a test with no release that runs. An
    unreadable file raises OSError."""
    root = Path(project_root)
    current = files(root, test)
    releases = _releases(root, current)
    state = test_release.state_of(root, test, current.fmt, current.documents, releases)
    if what_runs != config_manager.RUNS_LATEST:
        return RowVersion(state.label, state.tone)
    if state.number is not None and state.number == state.latest:
        return RowVersion(f"runs v{state.number}", "success")
    runs = _newest(test, current, releases)
    if runs.release is None:
        return RowVersion(f"runs {state.label}", "neutral")
    return RowVersion(
        f"runs v{runs.release}", "success", NEWER_DRAFT if state.number is None else ""
    )


def row_versions(project_root: Path, tests: list[str]) -> dict[str, RowVersion]:
    """The :class:`RowVersion` of each of *tests*, the setting read once; a test whose files
    cannot be read is left out (logged). For a worker: it reads every test's files."""
    root = Path(project_root)
    what_runs = mode(root)
    found = {}
    for test in tests:
        try:
            found[test] = row_version(root, test, what_runs)
        except OSError as exc:
            log.warning("The version of %s is not read: %s", test, exc)
    return found


def is_code(chosen: ToRun) -> bool:
    """*chosen* runs as a code test (its ``openhtf/test.py``)."""
    return chosen.fmt == test_format.CODE
