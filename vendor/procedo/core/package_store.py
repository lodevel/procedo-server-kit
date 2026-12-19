"""The one place that finds packages and the items they offer.

A package is a folder with one sub-folder per kind (``configs/``, ``skills/``, ...) and an
optional ``package.json``. Under ``packages/``, ``builtin/<id>/`` ships with the app.
``local/`` is the user's own loose items and ``installed/<id>/`` holds copied
folders and git clones. Nothing is kept here: a scan per call, the folders are small (the
templates the packages offer are kept by :mod:`export_packages`, which every report asks).
"""

from __future__ import annotations

import json
import logging
import os
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import app_home, app_settings, library_entry
from .library_entry import version_key

logger = logging.getLogger(__name__)

#: Report tools' folder, as their library kind's row names it.
_REPORT_TOOLS = library_entry.KINDS[library_entry.REPORT_TOOL].subpath

KINDS = (
    "capabilities",
    "configs",
    "exports",
    "reports",
    _REPORT_TOOLS,
    "wording",
    "wizards",
    "skills",
    "tools",
)

#: Kinds a menu lists by label, so the same id in two packages is fine. Every other kind is
#: referenced by id alone, so an id two switched-on packages offer is ambiguous.
_LABELLED = frozenset({"configs", "exports", "reports", _REPORT_TOOLS, "wording"})

_SINGULAR = {
    "capabilities": "Capability",
    "configs": "Config",
    "exports": "Export template",
    "reports": "Report template",
    _REPORT_TOOLS: "Report tool",
    "wording": "Wording set",
    "wizards": "Wizard",
    "skills": "Skill",
    "tools": "Tool",
}

_MARKERS = {
    "configs": "config.json",
    "exports": "schema.json",
    "reports": "schema.json",
    _REPORT_TOOLS: library_entry.KINDS[library_entry.REPORT_TOOL].manifest,
    "wording": "schema.json",
    "wizards": "skill.md",
    "skills": "skill.md",
    "tools": "tools.json",
}

#: What a ``package.json`` says of its package, as :func:`identity` reads it (``replaces`` is
#: ``procedo-kit pack check``'s: ``rules_packager_base.pack_check.REPLACES``).
IDENTITY_KEYS = ("id", "name", "version")

_OFF_KEY = "packages_off"
_CHANGED_KEY = "packages_changed"
LOCAL_ID = "local"
LOCAL_NAME = "Local"
#: What names a project's own templates where a default or a report says where its template
#: comes from (``export_packages.source_of``): no package may take it as its id.
PROJECT_ID = "project"


def packages_root() -> Path:
    return app_home.library_root() / "packages"


def builtin_root() -> Path:
    packages = app_home.root() / "packages" if app_home.is_installed() else packages_root()
    return packages / "builtin"


#: The app's own builtin package: the templates, wizards, skills and tools this repository ships.
APP_PACKAGE = "procedo"


def app_package_root() -> Path:
    return builtin_root() / APP_PACKAGE


def local_root() -> Path:
    return packages_root() / "local"


def installed_root() -> Path:
    return packages_root() / "installed"


@dataclass(frozen=True)
class Package:
    id: str
    name: str
    version: str
    root: Path
    place: str  # "builtin" | "local" | "installed"
    is_git: bool
    enabled: bool


@dataclass(frozen=True)
class Item:
    kind: str
    id: str
    version: str  # "" when the item is not versioned
    folder: Path
    package: Package
    #: The names of the files in *folder*, as the scan that found it listed it (a capability's:
    #: none, it was not listed): who reads the item further needs no listing of its own.
    files: tuple[str, ...] = field(default=(), compare=False, repr=False)


def _listing(folder: Path) -> tuple[tuple[str, ...], list[Path]]:
    """The names of *folder*'s files and its visible sub-folders, each sorted by name, from one
    listing (``os.scandir`` says which entry is which: no stat each)."""
    with os.scandir(folder) as entries:
        found = list(entries)
    files = tuple(sorted(e.name for e in found if e.is_file()))
    folders = sorted(
        (
            Path(e.path)
            for e in found
            if e.is_dir() and e.name[0] != "." and e.name != "__pycache__"
        ),
        key=lambda p: p.name,
    )
    return files, folders


def _subfolders(parent: Path) -> list[Path]:
    """Visible sub-folders of *parent*, sorted by name; none when it does not exist (the
    listing says so: no stat before it, which a scan would read again)."""
    try:
        return _listing(parent)[1]
    except (FileNotFoundError, NotADirectoryError):
        return []


def _manifest(root: Path, read: bytes | None = None) -> dict[str, Any]:
    """*root*'s ``package.json`` (*read*: its bytes when read already); ``{}`` when it is
    missing or not an object. No stat before the read: an import's inspection
    (``install_helper.detect``) listed it already, and a stat would be the same file read
    again."""
    path = root / "package.json"
    try:
        data = json.loads((path.read_bytes() if read is None else read).decode("utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as e:
        logger.warning("Ignoring unreadable %s: %s", path, e)
        return {}
    if not isinstance(data, dict):
        logger.warning("Ignoring %s: it is not a JSON object", path)
        return {}
    return data


def _text(manifest: dict[str, Any], key: str, default: str) -> str:
    value = manifest.get(key)
    return value if isinstance(value, str) and value else default


def identity(
    root: Path, fallback: str | None = None, read: bytes | None = None
) -> tuple[str, str, str]:
    """The ``(id, name, version)`` the package folder *root* declares in its
    ``package.json`` (*read*: its bytes when read already); *fallback* (default: the folder
    name) stands for a missing id, the id for a missing name (an installed package's folder
    is named by its id: the name a copy or clone gets before it is put there is the one a
    scan finds after), ``""`` for a missing version."""
    manifest = _manifest(root, read)
    id_key, name_key, version_key = IDENTITY_KEYS
    package_id = _text(manifest, id_key, fallback or root.name)
    return package_id, _text(manifest, name_key, package_id), _text(manifest, version_key, "")


def _switched_off() -> set[str]:
    return set(app_settings.strings(_OFF_KEY) or [])


def switched_on(package_id: str) -> bool:
    """The package *package_id* is switched on (no file read: the app settings are in memory)."""
    return package_id not in _switched_off()


def changed() -> None:
    """The packages' folders changed (one imported, removed, cloned, at another version, a
    template put in Local): a new mark in the app settings, where :func:`places` reads it.
    This app reads it at once; the other app, if it runs, at its settings watch's next look
    (about a second): what either keeps of a scan is then no longer the answer."""
    mark = uuid.uuid4().hex  # a mark, not a count: two apps changing at once never leave the same
    app_settings.queue_update(lambda data: data.update({_CHANGED_KEY: mark}))


Places = tuple[Path, Path, Path, frozenset[str], str]  # what a scan reads: see places()


def places() -> Places:
    """What a scan reads, beside what the folders hold when no app changed them: the three
    package folders, the ids switched off and the mark of the last change an app made
    (:func:`changed`). Whoever keeps a scan (:mod:`export_packages`) keeps it for these; no
    file is read (the app settings are in memory)."""
    mark = app_settings.typed(_CHANGED_KEY, str, "")
    return builtin_root(), local_root(), installed_root(), frozenset(_switched_off()), mark


def _package(root: Path, place: str, off: set[str]) -> Package:
    if place == "local":
        package_id, name, version = LOCAL_ID, LOCAL_NAME, ""
    else:
        package_id, name, version = identity(root)
    return Package(
        id=package_id,
        name=name,
        version=version,
        root=root,
        place=place,
        is_git=(root / ".git").exists(),
        enabled=package_id not in off,
    )


def packages() -> list[Package]:
    """Every package: builtin by name, then the local one, then installed by name."""
    off = _switched_off()
    found = [_package(root, "builtin", off) for root in _subfolders(builtin_root())]
    found.append(_package(local_root(), "local", off))
    found += [_package(root, "installed", off) for root in _subfolders(installed_root())]
    return found


def placed(found: list[Package], package: Package) -> list[Package]:
    """*found* (:func:`packages`, scanned before *package* was written) with the installed
    *package* in its place, replacing what its folder held: what a new scan would list, with
    no folder read again."""
    rest = [p for p in found if p.root != package.root]
    installed = sorted(
        [p for p in rest if p.place == "installed"] + [package], key=lambda p: p.root.name
    )
    return [p for p in rest if p.place != "installed"] + installed


def _reserved(package: Package) -> bool:
    """Whether *package* takes the id that names a project's own templates."""
    return package.id.casefold() == PROJECT_ID


def _split_duplicates(found: list[Package]) -> tuple[list[Package], list[tuple[Package, Package]]]:
    """The packages that count, in listing order, and each (winner, loser) pair sharing an id
    in any case (a folder name: Windows does not tell the cases apart). The first listed
    wins, so a builtin package beats an installed one, except that Local always does: a
    package naming itself "local" must not hide the user's own items. A package taking the
    project's id (:func:`_reserved`) never counts."""
    winners: dict[str, Package] = {}
    kept = [p for p in found if not _reserved(p)]
    for package in sorted(kept, key=lambda p: p.place != "local"):
        winners.setdefault(package.id.casefold(), package)
    counting = [p for p in kept if winners[p.id.casefold()] is p]
    clashes = [(winners[p.id.casefold()], p) for p in kept if winners[p.id.casefold()] is not p]
    return counting, clashes


def set_enabled(package_id: str, on: bool) -> None:
    def mutate(data: dict[str, Any]) -> Any:
        off = {v for v in data.get(_OFF_KEY, []) if isinstance(v, str)}
        if on:
            off.discard(package_id)
        else:
            off.add(package_id)
        data[_OFF_KEY] = sorted(off)

    app_settings.queue_update(mutate)


def _has_marker(files: tuple[str, ...], kind: str) -> bool:
    """Whether a folder holding *files* holds *kind*'s marker."""
    return any(name.lower() == _MARKERS[kind] for name in files)


def is_capability(folder: Path) -> bool:
    """Whether *folder* is a capability: it holds ``src/<pack>/rules/<version>/rules_index.json``
    (what the library lists and the installer accepts). Looks in ``src`` alone, never lists
    *folder* itself (an import's detection has listed it already)."""
    return any(index.is_file() for index in (folder / "src").glob("*/rules/*/rules_index.json"))


def capability_folders() -> list[Path]:
    """Every capability folder of every package, switched on or not (the builtin ones in an
    installed app's own folder, the Local and installed ones in its writable library)."""
    return [c for p in packages() for c in _subfolders(p.root / "capabilities") if is_capability(c)]


def _package_items(package: Package, kind: str) -> list[Item]:
    items = []
    for child in _subfolders(package.root / kind):
        if kind == "capabilities":
            if is_capability(child):
                items.append(Item(kind, child.name, "", child, package))
            continue
        files, subfolders = _listing(child)  # once: the item's files, or its versions
        if _has_marker(files, kind):
            items.append(Item(kind, child.name, "", child, package, files))
            continue
        versions = {v: f for v in subfolders if _has_marker(f := _listing(v)[0], kind)}
        if versions:
            newest = max(versions, key=lambda v: version_key(v.name))
            items.append(Item(kind, child.name, newest.name, newest, package, versions[newest]))
    return items


#: The items of each package, per kind, by its root (:func:`held`): a scan made already.
Held = dict[Path, dict[str, list[Item]]]


def offered_items(
    kind: str, counting: list[Package] | None = None, held_by: Held | None = None
) -> list[Item]:
    """Every item of *kind*, including shared ids, from the switched-on packages in
    *counting* (the packages that count, scanned when not given), in package order; their
    items as *held_by* has them, when given."""
    if counting is None:
        counting, _ = _split_duplicates(packages())
    return [
        item
        for package in counting
        if package.enabled
        for item in (
            held_by[package.root][kind] if held_by is not None else _package_items(package, kind)
        )
    ]


def offered_of(*kinds: str, found: list[Package]) -> dict[str, list[Item]]:
    """:func:`offered_items` of each of *kinds*, from one scan of the packages, *found*
    (:func:`packages`)."""
    counting, _ = _split_duplicates(found)
    return {kind: offered_items(kind, counting) for kind in kinds}


def _by_id(
    kind: str, counting: list[Package] | None = None, held_by: Held | None = None
) -> dict[str, list[Item]]:
    """The offered items of *kind* from *counting*, grouped by id."""
    grouped: dict[str, list[Item]] = {}
    for item in offered_items(kind, counting, held_by):
        grouped.setdefault(item.id, []).append(item)
    return grouped


def items(kind: str, found: list[Package] | None = None) -> list[Item]:
    """The items of *kind* in switched-on packages, in package order. An id offered by two
    packages is dropped for the kinds that are referenced by id (:func:`conflicts`). *found*:
    :func:`packages` as its caller scanned them already (scanned when not given)."""
    return items_of(kind, found=found)[kind]


def items_of(
    *kinds: str, found: list[Package] | None = None, held_by: Held | None = None
) -> dict[str, list[Item]]:
    """:func:`items` of each of *kinds*, from one scan of the packages (*found*: as
    :func:`items` takes it; *held_by*: their items listed already, :func:`held`'s by root)."""
    counting, _ = _split_duplicates(packages() if found is None else found)
    return {kind: _items(kind, counting, held_by) for kind in kinds}


def _items(kind: str, counting: list[Package], held_by: Held | None = None) -> list[Item]:
    grouped = _by_id(kind, counting, held_by)
    if kind in _LABELLED:
        return [item for group in grouped.values() for item in group]
    return [group[0] for group in grouped.values() if len(group) == 1]


def conflicts(
    found: list[Package] | None = None, held_by: Held | None = None
) -> dict[str, dict[str, list[Item]]]:
    """Per kind referenced by id, the ids two switched-on packages or more offer, each with its
    items in package order: the app uses none of them (:func:`items`) until all but one are
    switched off. One scan of the packages for every kind; none when *found* (the packages)
    and *held_by* (their items) are given."""
    counting, _ = _split_duplicates(packages() if found is None else found)
    return {
        kind: {
            item_id: group
            for item_id, group in _by_id(kind, counting, held_by).items()
            if len(group) > 1
        }
        for kind in KINDS
        if kind not in _LABELLED
    }


def held(package: Package) -> dict[str, list[Item]]:
    """The items *package* holds, per kind, whether it is switched on or off."""
    return {kind: _package_items(package, kind) for kind in KINDS}


def contents(package: Package) -> dict[str, list[str]]:
    """The item ids *package* holds, per kind, whether it is switched on or off."""
    return ids(held(package))


def ids(items: dict[str, list[Item]]) -> dict[str, list[str]]:
    """The ids of *items* (:func:`held`), per kind."""
    return {kind: [item.id for item in found] for kind, found in items.items()}


def find_item(kind: str, package_id: str, item_id: str) -> Item | None:
    """The item *item_id* of *kind* from package *package_id*, whether that package is
    switched on or off (a project seeded from one now off still finds its folder); the
    newest version of a versioned one. ``None`` when the package or the item is missing."""
    counting, _ = _split_duplicates(packages())
    for package in counting:
        if package.id == package_id:
            return next((i for i in _package_items(package, kind) if i.id == item_id), None)
    return None


def rules_index(folder: Path) -> Path:
    """A capability's newest ``src/<name>/rules/<ver>/rules_index.json``."""
    return max(
        folder.glob("src/*/rules/*/rules_index.json"),
        key=lambda f: version_key(f.parent.name),
    )


def newest_rules_index(rules: Path) -> Path | None:
    """The newest ``<ver>/rules_index.json`` of an installed pack's ``rules`` folder (the
    engine's ``pack_contract.rules_folder`` rule); None when it holds none."""
    return max(
        rules.glob("*/rules_index.json"), key=lambda f: version_key(f.parent.name), default=None
    )


def ble_name_prefixes() -> list[str]:
    """The advertised-name prefixes of the BLE terminals the switched-on capabilities
    declare (``pack_capabilities.ble_name_prefixes`` of each newest rules_index.json)."""
    found: list[str] = []
    for capability in items("capabilities"):
        try:
            index = json.loads(rules_index(capability.folder).read_text(encoding="utf-8"))
            prefixes = index["pack_capabilities"].get("ble_name_prefixes") or []
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            continue
        found += [p for p in prefixes if isinstance(p, str) and p]
    return list(dict.fromkeys(found))


def joined(names: list[str]) -> str:
    """*names* as a sentence lists them: ``A``, ``A and B``, ``A, B and C``."""
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]


def problems(found_packages: list[Package] | None = None, held_by: Held | None = None) -> list[str]:
    """What the Packages window shows: duplicate and reserved package ids and ambiguous item
    ids (from the packages and their items scanned already, when given: :func:`conflicts`)."""
    every = packages() if found_packages is None else found_packages
    found: list[str] = []
    _, clashes = _split_duplicates(every)
    for first, later in clashes:
        found.append(
            f'Package id "{first.id}" is used by {first.root.name} and {later.root.name}: '
            f"only {first.root.name} is read."
        )
    for package in filter(_reserved, every):
        found.append(
            f'Package id "{package.id}" names a project\'s own templates: '
            f"{package.root.name} is not read."
        )
    for kind, clashing in conflicts(every, held_by).items():
        for item_id, group in clashing.items():
            names = joined([item.package.name for item in group])
            found.append(f"{_SINGULAR[kind]} {item_id} is in {names}: switch one off.")
    return found


def ensure_local_layout() -> None:
    for kind in KINDS:
        (local_root() / kind).mkdir(parents=True, exist_ok=True)
