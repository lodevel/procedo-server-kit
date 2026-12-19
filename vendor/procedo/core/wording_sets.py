"""A person's wording sets: the sentences an export writes instead of the test's own lines.

A **wording set** is an item like a report template (:mod:`export_packages`): a folder holding a
``schema.json`` (``kind: "wording"``, its id, version and title) and one ``wording.<code>.json``
per language, with only the sentences this person wrote. The packs' sentences and Procedo's are
the engine's, never here. The sets live in the project (``config/templates/wording/<set>/``) and
in the packages' ``wording/`` folders, Local's included, laid out as ``exports/``.

**One set is in effect** (:func:`in_effect`), for reading and for saving: the one the project
names (``origin.default_wording_package``), else :data:`PC_SET`, looked up in the templates'
discovery order, the project's own copy first, then this PC's in Local, which serves every
project. One named that is nowhere is said, never replaced by another.

A language file maps a definition's name to its entry: ``{"text": [...], "words": {...},
"options": {...}}``, a text being the sentence itself, or ``{"text", "set"}`` for the form of the
definition that has this ``set``. The engine alone knows the definitions and says whether a
sentence fits; here a file is only read and written.

Qt-free. Every call reads or writes the disk: never on the GUI thread.
"""

from __future__ import annotations

import copy
import json
import logging
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Any

from . import atomic_write, export_packages, package_store, paths

log = logging.getLogger(__name__)

KIND = "wording"
#: The folder of the sets in a package and in a project's ``config/templates/``.
SUBDIR = "wording"
#: The PC's own set: its id, always the same, made by the first sentence saved.
PC_SET = "my_wording"
_PC_VERSION = "1.0.0"
_PC_SCHEMA = {
    "package_id": PC_SET,
    "package_version": _PC_VERSION,
    "title": "My sentences",
    "kind": KIND,
}

#: A project's own copy of the sentences it used, made by *For this project only*: always named by
#: the project that uses it.
PROJECT_SET = "project_wording"
_PROJECT_SCHEMA = {**_PC_SCHEMA, "package_id": PROJECT_SET, "title": "This project's sentences"}
#: The ids every PC and every project has: no name for a set that is shared.
OWN_SETS = (PC_SET, PROJECT_SET)

#: Where a set is: the project's own copy, Local, or another package (read-only).
PROJECT, LOCAL, PACKAGE = "project", "local", "package"
#: What a save is for (:func:`save_places`).
ALL_PROJECTS, THIS_PROJECT = "all_projects", "this_project"

#: A set's ``schema.json`` keys :func:`load_set` reads, and whether each is required (a published copy
#: also carries the library's hash and size: ``library_entry.KINDS[WORDING]``).
SCHEMA_KEYS = {"kind": True, "package_id": True, "package_version": True, "title": False}

_LANGUAGE = re.compile(r"[a-z]{2,3}")
_FILE = re.compile(r"wording\.([a-z]{2,3})\.json")


@dataclass(frozen=True)
class WordingSet:
    package_id: str
    version: str
    title: str
    root: Path
    place: str  # PROJECT, LOCAL or PACKAGE
    source: str  # "project", or the name of the package it comes from
    kind: str = KIND  # as a template's (export_packages.ExportPackage)


@dataclass(frozen=True)
class InEffect:
    """The set a project's exports use (None: the packs' sentences and Procedo's only)."""

    wording: WordingSet | None
    missing: str = ""  # the id of the set the project names and that is nowhere here


# ---------------------------------------------------------------------------
# Finding the sets
# ---------------------------------------------------------------------------


def project_wording_dir(project: Path) -> Path:
    """The project's own sets: ``<project>/config/templates/wording/``."""
    return Path(project) / "config" / "templates" / SUBDIR


def local_wording_dir() -> Path:
    """This PC's library of sets: ``packages/local/wording/<id>/<version>/``."""
    return package_store.local_root() / SUBDIR


def is_set(schema_bytes: bytes) -> bool:
    """Whether a ``schema.json`` of these bytes is a wording set's (a template's otherwise)."""
    schema = json.loads(schema_bytes)
    return isinstance(schema, dict) and schema.get("kind") == KIND


def load_set(
    folder: Path, place: str, source: str, schema_bytes: bytes | None = None
) -> WordingSet:
    """The set in *folder*; raises ``OSError`` or ``ValueError`` when it holds none.
    *schema_bytes*: its ``schema.json``'s bytes when they were read already."""
    schema = json.loads(schema_bytes or (folder / "schema.json").read_bytes())
    if not isinstance(schema, dict) or schema.get("kind") != KIND:
        raise ValueError(f'{folder / "schema.json"} is not a wording set (kind "{KIND}")')
    for key in (key for key, required in SCHEMA_KEYS.items() if required and key != "kind"):
        if not isinstance(schema.get(key), str) or not schema[key].strip():
            raise ValueError(f"{folder / 'schema.json'}: {key} must be a non-empty string")
    set_id = schema["package_id"]
    return WordingSet(
        set_id, schema["package_version"], schema.get("title") or set_id, folder, place, source
    )


def sets(project: Path | None) -> list[WordingSet]:
    """Every set *project* can use, in the order a lookup by id resolves: its own, then the
    switched-on packages'. One that does not load is logged and skipped."""
    folders = [
        (folder, PROJECT, "project")
        for folder in export_packages.project_folders(
            project_wording_dir(project) if project else None
        )
    ]
    folders += [
        (item.folder, LOCAL if item.package.place == "local" else PACKAGE, item.package.name)
        for item in export_packages.wording_items()
    ]
    found = []
    for folder, place, source in folders:
        try:
            found.append(load_set(folder, place, source))
        except (OSError, ValueError) as exc:
            log.warning("skipping wording set %s: %s", folder, exc)
    return found


def in_effect(project: Path | None) -> InEffect:
    """The one set the exports of *project* use and its saves start from (:func:`chosen`)."""
    named = export_packages.get_default_wording_package_id(project) if project else None
    return chosen(sets(project), named)


def chosen(found: list[WordingSet], named: str | None) -> InEffect:
    """The one of the sets *found* (:func:`sets`) that a project naming *named* uses: the first
    of that id, the project's own first; with no name, this PC's own in Local, never another of
    its id."""
    if not named:
        own = (s for s in found if s.package_id == PC_SET and s.place == LOCAL)
        return InEffect(next(own, None))
    wording = next((s for s in found if s.package_id == named), None)
    return InEffect(wording, named if wording is None else "")


# ---------------------------------------------------------------------------
# Reading a set
# ---------------------------------------------------------------------------


def languages(wording: WordingSet) -> list[str]:
    """The language codes *wording* has a file for, sorted."""
    return sorted(m[1] for f in wording.root.iterdir() if (m := _FILE.fullmatch(f.name)))


def entries(wording: WordingSet, language: str) -> dict[str, Any]:
    """The sentences of *wording* in *language*, by definition name; ``{}`` without that
    language. ``ValueError``, naming the file, when it is damaged: never taken for an empty
    one, which the next save would write over it."""
    path = _file(wording.root, language)
    try:
        data = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_each_once)
    except FileNotFoundError:
        return {}
    except ValueError as exc:
        raise ValueError(f"{path} is damaged: {exc}") from exc
    if not isinstance(data, dict) or not all(_is_entry(entry) for entry in data.values()):
        raise ValueError(f"{path} does not hold wording sentences")
    return data


def _each_once(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """An object of a file: a key written twice is refused, JSON would keep the last in silence."""
    found = dict(pairs)
    if len(found) < len(pairs):
        keys = [key for key, _value in pairs]
        raise ValueError(f"{next(k for k in keys if keys.count(k) > 1)} is written twice, keep one")
    return found


def _is_entry(entry: Any) -> bool:
    return (
        isinstance(entry, dict)
        and isinstance(entry.get("text", []), list)
        and all(isinstance(entry.get(part, {}), dict) for part in ("words", "options"))
    )


def counted(data: dict[str, Any]) -> tuple[int, int, int]:
    """How many sentences, words and option phrases a language's entries *data* hold."""
    words = [table for entry in data.values() for table in entry.get("words", {}).values()]
    options = [entry.get("options", {}) for entry in data.values()]
    return (
        sum(len(entry.get("text", [])) for entry in data.values()),
        *(sum(v is not None for t in tables for v in t.values()) for tables in (words, options)),
    )


def engine_sets(wording: WordingSet | None, data: dict[str, Any]) -> list[dict[str, Any]]:
    """The entries *data* of a language of *wording* (None: this PC's set, not made yet) as the
    engine takes them (its ops' ``sets``): one set or none, ``project`` or ``pc`` in its answers.
    Words and options without a sentence say nothing: they are left out."""
    name = "project" if wording is not None and wording.place == PROJECT else "pc"
    written = {
        step: entry
        for step, entry in data.items()
        if not isinstance(entry, dict) or entry.get("text")  # a damaged one: the engine's to say
    }
    return [{"name": name, "sentences": written}] if written else []


def file_text(data: dict[str, Any]) -> str:
    """A language's entries *data* as its file has them: a step a line, as the packs' files."""
    if not data:
        return "{}\n"
    lines = ",\n".join(
        f"  {json.dumps(name)}: {json.dumps(entry, ensure_ascii=False)}"
        for name, entry in data.items()
    )
    return f"{{\n{lines}\n}}\n"


# ---------------------------------------------------------------------------
# Writing: for all the person's projects (a Local set), or for this project only (its copy)
# ---------------------------------------------------------------------------


def save_places(project: Path | None, used: InEffect) -> dict[str, Path]:
    """Where a sentence can be saved, from the set in effect (*used*) alone, so that it always
    shows in this *project*: the folder each scope writes, :data:`ALL_PROJECTS` first when it
    is there (the window's first choice).

    For all projects: the Local set in effect, :data:`PC_SET` when there is none yet, unless
    the Local package is switched off (no export would use it). For this project only: the
    project's own set in effect, else its copy, :data:`PROJECT_SET`. With a set of its own in
    effect, or a package's (read-only), only :data:`THIS_PROJECT`. Nowhere while the project names
    a set this PC does not have: a sentence saved elsewhere would not show."""
    if used.missing:
        return {}
    wording = used.wording
    places = {}
    if wording is None and package_store.switched_on(package_store.LOCAL_ID):
        places[ALL_PROJECTS] = local_wording_dir() / PC_SET / _PC_VERSION
    elif wording is not None and wording.place == LOCAL:
        places[ALL_PROJECTS] = wording.root
    if project is not None:
        own = wording is not None and wording.place == PROJECT
        places[THIS_PROJECT] = wording.root if own else _project_copy(project)
    return places


def _project_copy(project: Path) -> Path:
    return project_wording_dir(project) / PROJECT_SET


def added(set_id: str, version: str, title: str) -> tuple[str, bytes]:
    """What a set gets when it is added to a project as it is: its folder's name, its id, and its
    ``schema.json``. This PC's own becomes the project's copy."""
    schema = {"package_id": set_id, "package_version": version, "title": title, "kind": KIND}
    if set_id == PC_SET:
        schema = _PROJECT_SCHEMA
    return schema["package_id"], (json.dumps(schema, indent=2) + "\n").encode()


class SetChanged(ValueError):
    """The project uses another set than the one the person was looking at: nothing is written."""


class CopyThere(ValueError):
    """The write would replace a copy of sentences the project no longer uses: the person is
    asked first."""


@dataclass(frozen=True)
class Target:
    """Where a write goes and what is there now (:func:`target`)."""

    project: Path | None
    wording: WordingSet | None  # the set in effect
    scope: str
    folder: Path
    language: str
    entries: dict[str, Any]  # the set in effect's, in *language*, as the file has them

    def write(self, data: dict[str, Any]) -> WordingSet:
        """*data* as all the sentences in the language, the rest of the set kept: one write. The
        set they are in, made when it was not there: for this project only, a copy of the set in
        effect, which the project then names."""
        wording, folder, language = self.wording, self.folder, self.language
        if wording is not None and wording.root == folder:
            atomic_write.write_text(_file(folder, language), file_text(data))
            return wording
        if self.scope == ALL_PROJECTS:
            if folder.exists():  # not the set in effect: damaged
                raise ValueError(f"{folder} is there but cannot be read: repair or remove it.")
            _make(folder, None, _PC_SCHEMA, language, data)
            export_packages.read_again()  # Local offers one more: the other app sees it too
            return load_set(folder, LOCAL, package_store.LOCAL_NAME)
        name = partial(export_packages.set_default_wording_package_id, self.project)
        try:
            # Named before it takes the place of the copy there, which a failure so leaves.
            _make(folder, wording, _PROJECT_SCHEMA, language, data, last=lambda: name(PROJECT_SET))
        except BaseException:
            if export_packages.get_default_wording_package_id(self.project) == PROJECT_SET:
                name(wording.package_id if wording and wording.package_id != PC_SET else None)
            raise
        return load_set(folder, PROJECT, "project")


def target(
    project: Path | None,
    seen: InEffect,
    scope: str,
    language: str,
    may_replace: bool = False,
) -> Target:
    """Where *scope* writes (:func:`save_places`), everything read now. :class:`SetChanged` when
    the set in effect is not *seen*, the one the person was looking at; :class:`CopyThere` when
    the write would replace a copy, unless *may_replace*; ``ValueError`` when it has no place."""
    used = in_effect(project)
    wording = used.wording
    if (used.missing, wording and wording.root) != (
        seen.missing,
        seen.wording and seen.wording.root,
    ):
        raise SetChanged("This project uses other sentences than those shown: nothing was changed.")
    folder = save_places(project, used).get(scope)
    if folder is None:
        raise ValueError(one_place_text(used))
    other = wording is None or wording.root != folder
    if scope == THIS_PROJECT and other and not may_replace and folder.exists():
        raise CopyThere(str(folder))
    return Target(
        project, wording, scope, folder, language, entries(wording, language) if wording else {}
    )


def one_place_text(used: InEffect) -> str:
    """Why, with the set *used* in effect, a sentence is not saved for every project
    (:func:`save_places`): for this one only, or nowhere."""
    if used.missing:
        return (
            f"This project uses the wording set {used.missing}, which this PC does not have. Get "
            "it from Server Library…, or choose another one: Project Configuration, Reports "
            "and exports. Until then, nothing can be saved here."
        )
    if used.wording is None:
        return (
            "The Local package is switched off: a sentence is saved for this project only. "
            "To save for all your projects, switch Local on in Packages."
        )
    whose = "its own sentences"
    if used.wording.place == PACKAGE:
        whose = f"the sentences of {used.wording.source}"
    return (
        f"This project uses {whose}: a change is saved for this project only. To change "
        "that: Project Configuration, Reports and exports."
    )


def _make(
    folder: Path,
    start: WordingSet | None,
    schema: dict[str, str],
    language: str,
    data: dict[str, Any],
    last: Callable[[], None] = lambda: None,
) -> None:
    """Make the set *folder*, whole or not at all, in place of the one there: a copy of *start*
    (None: an empty one) under *schema*'s id and title, with *data* in *language*. *last* is done
    once the new one is ready, before it takes its place."""
    files = {
        "schema.json": json.dumps(schema, indent=2) + "\n",
        _file(folder, language).name: file_text(data),
    }

    def fill(new: Path) -> None:
        if start is not None:
            kept = {name: text.encode() for name, text in files.items()}  # not read again
            paths.copy_tree(start.root, new, kept=kept)
        for name, text in files.items():
            atomic_write.write_text(new / name, text)
        last()

    try:
        new = paths.new_copy_folder(folder)
    except FileNotFoundError:  # the first set there
        folder.parent.mkdir(parents=True, exist_ok=True)
        new = paths.new_copy_folder(folder)
    paths.replace_with(folder, new, fill)


def merged(data: dict[str, Any], sentences: Iterable[dict[str, Any]]) -> dict[str, Any]:
    """A language's entries *data* with *sentences* in them, the rest kept.

    Each is ``{"name", "set", "text", "words", "options", "beside"}``, *name* the only one
    required: its text replaces the sentence of that definition and ``set``, its words
    (``{field: {word: said}}``) and options (``{option: phrase}``) are added to the entry's.
    Without a text, they go beside the sentence that is there, *beside* when there is none."""
    data = copy.deepcopy(data)
    for sentence in sentences:
        _put(data.setdefault(sentence["name"], {}), sentence)
    return data


def _put(entry: dict[str, Any], sentence: dict[str, Any]) -> None:
    given = sentence.get("set") or {}
    cases = _without(entry.get("text", []), given)
    text = sentence.get("text")
    if not text and len(cases) == len(entry.get("text", [])):  # none there to go beside
        text = sentence.get("beside")
    if text:
        if not entry.get("text"):
            entry.clear()  # words left with no sentence: they said nothing, and do not come back
        entry["text"] = [*cases, {"text": text, "set": given} if given else text]
    for field, words in (sentence.get("words") or {}).items():
        entry.setdefault("words", {}).setdefault(field, {}).update(words)
    if options := sentence.get("options"):
        entry.setdefault("options", {}).update(options)


def _without(cases: list, given: dict[str, Any]) -> list:
    """*cases* without the one whose ``set`` is *given* (``{}``: the one that has none)."""
    return [c for c in cases if ((c.get("set") or {}) if isinstance(c, dict) else {}) != given]


def without(data: dict[str, Any], name: str, given: dict[str, Any]) -> dict[str, Any]:
    """A language's entries *data* without the sentence of the definition *name* whose ``set``
    is *given* (``{}``: none). Its other sentences stay, and its words and options with them;
    with the last one they go: they count only for the sentences beside them."""
    data = copy.deepcopy(data)
    cases = _without(data.get(name, {}).get("text", []), given)
    if cases:
        data[name]["text"] = cases
    else:
        data.pop(name, None)
    return data


def remove_language(wording: WordingSet, language: str) -> None:
    """Remove every sentence of *wording* in *language*, and the language from it."""
    _file(wording.root, language).unlink(missing_ok=True)


def _file(root: Path, language: str) -> Path:
    if not _LANGUAGE.fullmatch(language):
        raise ValueError(f"{language!r} is not a language code: two or three small letters.")
    return root / f"wording.{language}.json"
